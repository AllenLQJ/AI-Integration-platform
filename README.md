# Agent Hub

**English** | [简体中文](README.zh-CN.md)

A local Agent Hub for coordinating Codex, Claude Code, Muse, and Antigravity CLI through one MCP interface. An independent daemon runs tasks, while SQLite stores their state, events, and results. Coding tasks can use isolated Git worktrees and return diffs for review. Collected edit_worktree diffs and untracked text excerpts share a 1 MiB UTF-8 budget (Workspaces.MAX_ARTIFACT_BYTES); over-budget payloads set artifact_truncated with artifact_omitted file reasons instead of returning a partial diff as complete. Path lists such as artifact_omitted and changed_files are metadata outside that byte budget; the whole result JSON is not capped.

Agent Hub development began with the [initial design on October 9, 2026](https://github.com/AllenLQJ/agent-hub/commit/9fdd68f31001c246d061a869e1042facfbfb8db6). The first Windows version was [validated on October 10, 2026](https://github.com/AllenLQJ/agent-hub/commit/6eb54bc2d2700bda6aa2f86e9589c2c9d22b591d).

In an Orca workspace, run `agent-hub dashboard --orca` to open or reuse the live dashboard. The [optional local launcher](docs/dashboard.md#orca-launcher) also supports `agent-hub` without arguments.

**Python 3.10+ · Windows / macOS · Service version 0.3.1 · 20 MCP tools**

**Portable extensions:** [Executor plugins and command bridges](docs/executor-plugins.md) connect new AI tools without editing Hub core. Install plugins into the Hub environment; keep credentials, machine configuration and task state in each device's private data directory. Includes an independently installable example and macOS contract CI on Python 3.10 and 3.12.

## Features

- Persistent tasks, idempotent submission, session continuation, event cursors, and bounded waits.
- Executor-specific modes and permission descriptions, with isolated worktrees for editing tasks.
- Independent verification, artifact evidence, a local workbench, controller handoff, and opt-in content review through a configured text-only executor.
- Remote Hub access over standard SSH, optionally using an existing Tailscale network, without exposing the Hub on the public internet.
- A [read-only dashboard](docs/dashboard.md) with task-chain search, a unified collaboration/operation timeline (messages plus observed/reported file, command, and test operations), execution events, separate verification status, and aggregate `work_status` labels (`workStatusLabel` in the UI). Open it locally with `agent-hub dashboard`: the default live view shows one controller's tasks (label = MCP session directory, e.g. an Orca worktree) with current steps, latest messages, branch diff stats, queue reasons and executor capacity; `--history` opens the task-chain view. Packaged static assets need no Node.js runtime. Controllers can append observed activities with authenticated `record_activity`, which shares `normalize_activity` (output excerpts <=16 KiB UTF-8 after redaction; does not auto-capture unpublished client internals).

Implementation, historical live validation, and unverified behavior are documented separately. `ready=true` means execution has finished. For tasks with acceptance criteria, also inspect `verification` and `work_status`.

## Contents

- [macOS setup](#macos-setup) · [Windows setup](#windows-setup)
- [SSH and Tailscale](#ssh-and-tailscale) · [Connect an orchestrator](#connect-an-orchestrator)
- [Submit tasks](#submit-tasks) · [Executor limitations](#executor-limitations)
- [Diagnostics and validation](#diagnostics-and-validation) · [Task modes and permissions](#task-modes-and-permissions)
- [HubGateway](#hubgateway-v1-service-version-031) · [Muse human intervention](#muse-human-intervention)
- [Task verification](#independent-task-verification-phase-1) · [Workbench and controllers](#workbench-and-controllers-phase-2)
- [Nodes and artifact transfer](#nodes-and-artifact-transfer-phase-3) · [Historical validation](#historical-validation)

## macOS setup

Create an environment in the source directory with Python 3.10 or later. Python 3.12.14 and uv were used in the recorded macOS validation:

```zsh
uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python -e .
.venv/bin/python -m agent_hub status
.venv/bin/python -m agent_hub mcp
```

Configure executor paths in `~/.agent-hub/config.json`. For CLI executors (`codex`, `claude`, `antigravity`), `executable` supports environment variables, `~`, glob patterns, or a command resolved through `PATH`. Multiple glob matches use the newest modification time. For example, `%LOCALAPPDATA%/OpenAI/Codex/bin/*/codex.exe` accommodates changing installation directories. Paths are resolved for each diagnosis and launch; `status` includes `resolved_executable`. Absolute paths remain supported.

Muse and Remote use their own connection settings rather than this CLI resolver. Muse connects over HTTP to a single token-managed **Muse Gadget Link bridge** (`bridge_url` and `token_file`, `register_device=False`; see [config.example.json](config.example.json)). Register MCP with the absolute path to `.venv/bin/python` and arguments `["-m", "agent_hub", "mcp"]`.

Keep login data, device tokens, and model keys in each executor's private user configuration.

Optional [portable diagnostic helpers](docs/portable-helpers.md) remain available for opt-in live CLI preflight probes.

## Windows setup

Use Python 3.10 or later and run from the source directory:

```powershell
& 'C:\path\to\python.exe' -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-windows.lock
.\.venv\Scripts\python.exe -m pip install --no-deps -e .
```

Configure `%USERPROFILE%\.agent-hub\config.json` using [config.example.json](config.example.json). Replace sample paths and proxy placeholders. A network proxy such as `127.0.0.1:PORT` is separate from Claude's CCR model router on port 3456. Do not put cookies or model keys in Hub configuration.

The scheduler defaults to 10 total tasks and 5 per executor. Override either limit in `concurrency`, for example `{"concurrency":{"global":10,"per_agent":{"codex":1}}}`. Limits accept integers from 1 to 32. Tasks sharing the same actual workspace run serially, except read-only tasks that cannot write the original directory (enforced read-only such as Claude `read_only`/`text_only`, or Antigravity `read_only`, which runs in a disposable copy): those share it, and a waiting writer keeps new readers out. `concurrency.shared_read_only` sets this: `safe` (default), `all` (also prompt-only read-only, e.g. Codex `read_only` without a sandbox), or `off` (always serial). Apply changes with `python -m agent_hub restart`; the new daemon loads the new configuration.

```powershell
.\.venv\Scripts\python.exe -m agent_hub status
.\.venv\Scripts\python.exe -m agent_hub mcp
# Explicit stop: local tasks are cancelled; remote work may continue.
.\.venv\Scripts\python.exe -m agent_hub stop
```

MCP uses stdio. Set `command` to the environment's absolute `python.exe` path and `args` to `["-m", "agent_hub", "mcp"]`. `AGENT_HUB_DATA_DIR` selects another private data directory. The default directory is protected for the current OS user; the Hub does not listen on external network interfaces. Windows automatic startup uses WMI so closing MCP does not terminate the daemon. If WMI is disabled by policy, start the `daemon` command in a terminal first.

## SSH and Tailscale

Machines on different networks can use an existing Tailscale network for SSH connectivity without a public IP or port forwarding. The Hub invokes the target's private Hub through local `ssh`; it does not install, sign in to, or manage Tailscale.

Recorded live validation covered Windows calling a Mac Hub, with Codex, Claude, Muse, Grok, and Cursor completing tasks. Transport fixes in `5ca9724` send JSON as UTF-8 bytes, invoke Python with `-X utf8`, and distinguish RPC errors from task failures. Unconfirmed submission/continuation is not automatically resent; any known target task ID is retained.

1. Install Tailscale on both machines and join the same tailnet or an appropriately shared network.
2. Confirm the peer is online with the client or `tailscale status`.
3. Configure an SSH alias using the peer's Tailscale IP or MagicDNS name. Keep port, key, and ProxyJump settings in SSH configuration.
4. Supply `--ssh-host`, `--remote-python`, and `--remote-data-dir`, or Remote fields `ssh_host`, `python`, and `data_dir`. Remote paths and task `cwd` refer to the target machine. Omitted new CLI connection options retain existing POSIX behavior.

Example SSH configuration for Windows calling a Mac; replace all placeholders:

```text
Host mac-hub
    HostName <Tailscale IP or MagicDNS name>
    User <Mac username>
    IdentityFile <path to the dedicated private key on Windows>
```

Connect manually with `ssh mac-hub` once to verify and accept the host fingerprint into `known_hosts`. The Hub uses `BatchMode=yes`, `StrictHostKeyChecking=yes`, and `ConnectTimeout=5`; unknown or changed host keys are rejected without prompting.

```powershell
.\.venv\Scripts\python.exe -m agent_hub status --ssh-host mac-hub --remote-python /path/to/project/.venv/bin/python --remote-data-dir /Users/your-name/.agent-hub
```

```json
{"agents":{"remote-worker":{"kind":"remote","platform":"darwin","ssh_host":"mac-hub","python":"/path/to/project/.venv/bin/python","data_dir":"/Users/your-name/.agent-hub","agent":"claude","cwd":"/Users/your-name/project","mode":"read_only"}}}
```

The target must accept the key and have the Hub and executor installed. Node declarations do not prove connectivity; `remote_connection_verified` remains `false`. Keys, `authorized_keys`, and configuration stay private. Connectivity depends on the user's tailnet and network environment. The cross-network live record covers Windows-to-macOS, not a live native Windows OpenSSH target.

### Native Windows SSH targets

For a Hub running under native Windows Python, pass `--remote-platform windows` and match the target OpenSSH default shell with `--remote-shell cmd` or `powershell`. Windows defaults to `cmd` if shell is omitted. The Hub does not probe/change DefaultShell or automatically fall back. Target `PATH` must resolve `powershell.exe` (Windows PowerShell 5.1); custom launchers, WSL, and Git Bash are outside this support.

```sh
python -m agent_hub status --ssh-host windows-hub --remote-platform windows --remote-shell cmd --remote-python 'C:/Hub/.venv/Scripts/python.exe' --remote-data-dir 'C:/Users/your-name/.agent-hub'
```

This uses POSIX shell quoting; use double quotes from Windows cmd. The same flags apply to `rpc`, `show`, and `mcp`. Send RPC arguments on stdin with `--arguments -`; prompts do not belong in the remote command.

```json
{"agents":{"windows-worker":{"kind":"remote","platform":"windows","shell":"cmd","ssh_host":"windows-hub","python":"C:/Hub/.venv/Scripts/python.exe","data_dir":"C:/Users/your-name/.agent-hub","agent":"claude","cwd":"D:/中文 项目","mode":"read_only"}}}
```

Drive-absolute and ordinary UNC paths are supported. Environment variables and `~` are not expanded. Drive-relative paths (`C:foo`), roots without a drive, control characters, device namespaces, ADS, and illegal filename characters are rejected. UNC access depends on the SSH user's permissions; the Hub does not provision network credentials. Unicode, spaces, quotes, `&`, `$`, backticks, `%`, `!`, and `^` are treated literally.

Both shells use a fixed `powershell.exe -NoProfile -NonInteractive -EncodedCommand` script encoded as UTF-16LE/Base64. PowerShell literals double ASCII and U+2018/U+2019/U+201A/U+201B single quotes according to [CodeGeneration.EscapeSingleQuotedStringContent](https://learn.microsoft.com/en-us/dotnet/api/system.management.automation.language.codegeneration.escapesinglequotedstringcontent).

Python starts through .NET `ProcessStartInfo` with `UseShellExecute=false` and `RedirectStandardInput=false`, inheriting SSH stdin. The script does not read stdin, reference `$input`, or create a text pipeline. stdout/stderr are forwarded independently as bytes through concurrent `BaseStream.CopyToAsync` calls. Forwarding-task return values are suppressed. The outer PowerShell launcher uses the same method to avoid turning native stderr warnings into error records that corrupt JSON. Python uses `-X utf8`; Windows CRT quoting preserves paths/trailing backslashes, and the child exit code is returned explicitly. Initialization/forwarding exceptions go to stderr and exit 1. Strict host-key checks, uncertainty handling, and the 8,000-character command limit remain in effect.

Source references include [.NET Framework Process](https://github.com/microsoft/referencesource/blob/main/System/services/monitoring/system/diagnosticts/Process.cs) and PowerShell 7.4 [ConsoleHost](https://github.com/PowerShell/PowerShell/blob/v7.4.0/src/Microsoft.PowerShell.ConsoleHost/host/msh/ConsoleHost.cs), [Executor](https://github.com/PowerShell/PowerShell/blob/v7.4.0/src/Microsoft.PowerShell.ConsoleHost/host/msh/Executor.cs), and [NativeCommandProcessor](https://github.com/PowerShell/PowerShell/blob/v7.4.0/src/System.Management.Automation/engine/NativeCommandProcessor.cs). Their input-pipeline behavior informed the direct .NET launcher; source inspection does not replace Windows PowerShell 5.1 target testing. The launcher does not use unsupported `-InputFormat None`; [5.1 documentation](https://learn.microsoft.com/en-us/powershell/module/microsoft.powershell.core/about/about_powershell_exe?view=powershell-5.1) lists Text/XML.

sshd still starts outer `cmd /c` or `powershell -c`. The Hub does not disable AutoRun/profile or change SSH configuration. Outer initialization must not write stdout, read stdin, or alter standard handles; inner `-NoProfile` cannot undo those effects.

Configured Remote nodes must explicitly declare `platform` as `darwin`, `linux`, or `windows`; `shell=posix` applies to macOS/Linux. Existing POSIX CLI and direct `SshClient`/Remote construction retain default `platform=posix` behavior.

Windows process tests use outer `cmd.exe /c` and `powershell.exe -c`, covering large UTF-8 stdin, smart quotes and injection paths, official escaping API comparison, separate stderr warnings, exit codes 0/37, and JSON integrity. They skip on macOS/Linux. These tests do not replace OpenSSH end-to-end validation; run `python -m unittest discover -s tests -p test_remote.py -v` in the target environment and separately validate actual SSH connectivity.

## Connect an orchestrator

### Orchestrator skill discovery and maintenance

Edit only the canonical sources under `skills/` ([`skills/agent-hub-orchestrator/SKILL.md`](skills/agent-hub-orchestrator/SKILL.md) and [`skills/plan-code-review-workflow/`](skills/plan-code-review-workflow/SKILL.md), including `templates/SPEC.md`, `templates/plan.md`, and the on-demand `references/*.md`), then run from the repository root:

```sh
python scripts/sync_skills.py
python scripts/sync_skills.py --check
```

The script synchronizes complete copies of all canonical skills and bundled templates into `.agents/skills/` (Codex and Cursor), `.claude/skills/` (Claude Code), and `src/agent_hub/skills/` (Python package). Do not edit those mirror copies directly. `--check` writes nothing and fails if any mirror copy is missing, stale, or orphaned; CI runs it on macOS. LF/CRLF differences are ignored.

To scaffold `SPEC.md` and `docs/plan.md` from the `plan-code-review-workflow` templates for a new feature or refactor, run:

```sh
python scripts/init_pcr_handoff.py --feature "<Feature / Refactor Name>"
```

These project directories allow discovery in supported local clients working in this repository, with custom skills enabled. Discovery does not guarantee invocation: explicitly request `agent-hub-orchestrator` or `plan-code-review-workflow` when needed and verify actual tool calls. Hub MCP must be connected separately. This does not install user-level skills, configure other repositories, or transfer files to remote/web orchestrators. Installing the Python package alone does not register the skills with a client.

### Connect Hub MCP

Codex and Claude Code can connect to Hub as orchestrators. Retired executor names (`cursor`, `cursor_cli`, `grok_build`, `grokbot`) are rejected with a clear configuration error.

Register `agent_hub` in MCP settings with the absolute environment Python path and `["-m", "agent_hub", "mcp"]`. Reload MCP or open a new chat to discover tools such as `create_work_item`, `submit_task` requiring `work_item_id`, `link_task`, `reconcile_task`, and `record_activity` (see the header for the current tool count). Update registered paths when moving source or environments; each device uses its own paths.

Example Claude Code configuration; substitute your own absolute Python path:

```json
{"mcpServers":{"agent_hub":{"command":"D:/path/to/agent-hub/.venv/Scripts/python.exe","args":["-m","agent_hub","mcp"],"env":{"PYTHONUTF8":"1"}}}}
```

Start with `claude --strict-mcp-config --mcp-config <absolute-path-to-config>`. The orchestrator must load Hub MCP; do not reuse the executor's empty MCP configuration or `--safe-mode`. Recorded Claude/DeepSeek API testing used `ENABLE_TOOL_SEARCH=false`, followed by explicit authorization for the needed Hub tools. Set it for the current terminal if needed, such as `$env:ENABLE_TOOL_SEARCH='false'`, and follow normal tool authorization without changing global permissions.

Example request: delegate research to Muse through `agent_hub` using `delegate` and the project's absolute directory, save the task ID, then retrieve `answer` and `source_urls` after `ready=true`. Check actual MCP calls and task results rather than relying on the model's description.

## Submit tasks

1. Call `list_agents` for configuration, versions, and modes.
2. Call `submit_task(request_id, agent, prompt, cwd, mode)` and save the returned `id`.
3. Call `wait_for_task(task_id, after_seq=0, timeout_seconds=10)`, or query `get_task` / `get_events` directly.
4. Read `get_result(task_id)` when `ready=true`.
5. Use `continue_task(request_id, task_id, prompt)` to reuse the native session and workspace; it returns a child task ID.

Use a stable, unique `request_id`. The same key/content executes once; changed content returns `REQUEST_CONFLICT`. Execution timeouts range from 10 to 7,200 seconds, defaulting to 1,800. Closing the orchestrator does not change the deadline.

### Waiting for tasks

`wait_for_task` is read-only, with a maximum/default per-call wait of 10 seconds; zero returns immediately. It returns early for `succeeded`, `failed`, `timed_out`, `cancelled`, `interrupted`, or `delivery_unknown`, and for Muse human intervention. MCP and authenticated loopback HTTP `/rpc` share its contract.

Responses include `state`, `events`, `next_seq`, `has_more`, and `timed_out`. The MCP tool returns a compact page by default: `events` is replaced by `event_count` and `last_message` (≤500 characters), so polling does not copy executor tool output into the controller context; pass `include_events=true` for the full page. HTTP `/rpc` always returns the full page.

For long tasks, run `python -m agent_hub wait <task_id>[,<task_id>...] --timeout SECONDS` in a background shell instead of polling: it blocks without consuming controller context and exits 0 when every task is terminal, 3 when one needs the user, and 2 on timeout. To wait for subscription quota instead, use `python -m agent_hub wait-quota <executor>` (see `docs/quota.md`). `python -m agent_hub deliver` takes a finished batch item through sandboxed acceptance, cross-family review and landing on its stage branch (see `docs/deliver.md`).

MCP `get_result` likewise replaces `artifacts.diff` with `artifacts.diff_stat` (per-file added/removed lines, `diff_bytes`) by default; pass `include_diff=true`, or run `git diff <baseline>` in `artifacts.workspace`, for the full text. `timed_out=true` means this wait expired; it does not cancel/resend the task. A task deadline instead produces `state="timed_out"` with the wait's `timed_out=false`.

Persist the last received `next_seq`. Continue with that cursor until terminal, draining remaining events while `has_more=true` before reading the final result. Pages contain at most 200 events and advance only through returned events. Resume from the last received cursor after disconnection and deduplicate by `seq`; do not resubmit a task because a wait response was lost.

The orchestrator continues the wait loop. The Hub does not wake finished chats or send desktop notifications. Shutdown returns `SERVICE_STOPPING`; reconnect with the same task/cursor. After updating the code, `python -m agent_hub restart` drains the daemon (no new task starts; running tasks and verification finish; queued tasks wait for the new daemon) and starts it from the current code; if work is still running after `--timeout` seconds (default 3600) the old daemon keeps running. `stop --drain` does the same without starting a new one; plain `stop` cancels running tasks, which then report `SERVICE_STOPPED`. `status` prints `hub.stale` when the daemon runs older code than the checkout, and MCP `get_capabilities` reports `runtime.stale` for the daemon and the MCP server itself; reload MCP in the client for the latter. Earlier eight-tool live validation is historical.

Coding uses `edit_worktree` based on committed `HEAD`. Tracked files must be clean and a baseline commit must exist. Untracked files stay in the original directory, are excluded from the task worktree, and appear in `excluded_untracked_files`; `baseline` records the commit SHA. Deliberately prepare a baseline if uncommitted content is required. The Hub returns diffs, changed files, and log paths without automatically committing, merging, or deleting worktrees. Worktrees are not security sandboxes, and completion claims are not proof of passing tests.

## Executor limitations

- **Antigravity:** `read_only`, `edit_worktree`, and `delegate`. Named profiles (`antigravity`, `antigravity_hydrogen`, `antigravity_claude`) bind canonical `agy` model IDs via `"model"` in `config.json` (and optional `os_sandbox`).
- **Codex:** `read_only` uses Codex's read-only sandbox (or opt-in `readonly_sandbox="disabled"` under `danger-full-access`); `edit_worktree` uses workspace-write. User MCP configuration is not loaded. The built-in `codex` defaults to Astra. Set `agents.codex.model` in `config.json` to override it via `-m <model>`. Restart the daemon and check `list_agents`. Additional named profiles (such as `codex_sol`) can be configured with `"kind": "codex"`. Windows defaults to MXC, used in recorded Codex 0.162.0 probes. Configure `windows_sandbox` explicitly on other devices as appropriate; do not disable sandboxing to bypass permission issues.
- **Claude:** recorded authentication uses Windows CCR/apiKeyHelper and the macOS DeepSeek Anthropic-compatible API; subscription authentication is unverified. `text_only` has no tools; `read_only` allows Read/Glob/Grep; `edit_worktree` adds Edit/Write, without commands. Safe mode disables custom skills/plugins; empty strict MCP configuration prevents recursion.
- **Muse:** `delegate` and `continue` via a single token-managed **Muse Gadget Link bridge** (`bridge_url` + `token_file`, outbound-only `register_device=False`), without Hub-enforced read-only access. Cloud and connected-machine writes depend on Muse/client permissions and approvals. Initial tasks create independent UUID side chats; continuations reuse `session_id` with baseline seq tracking. Session/message sequence/final-answer markers correlate replies across two stable polls without certifying a complete remote workflow. Because Gadget Link credentials do not allow `/api/chat/cancel`, `remote_cancel=false`: cancellation stops local waiting only and remote work may continue. Uncertain sends (`DELIVERY_UNKNOWN`) are never automatically retried. Human-in-the-loop pauses (`waiting_for_user` / `resume_task`) remain supported via `muse_wait.py`.
- *(Retired on 2026-12-17: legacy cookie-based `muse-mcp`, Cursor / `grok_build`, and `grokbot` adapters have been removed; historical task records remain readable in the dashboard and token usage reports.)*

Daemon recovery marks `running`/`cancelling` as `interrupted`, without killing old PIDs or rerunning tasks. Workspaces with uncertain old execution are quarantined; direct continuation is rejected and already queued tasks in that workspace also become interrupted. Other workspaces' queues continue. The `WORKSPACE_UNCERTAIN` error lists the blocking tasks in `details.quarantined_tasks`; after inspecting their workspace and processes, run `agent-hub clear-quarantine <task_id or path>` (dry run) and add `--apply` to clear the mark with an audit event. Unfinished tasks cannot be cleared. Normal terminal results can reuse saved `session_id`. Force-killing a macOS daemon does not guarantee its old executors stop.

Recorded macOS live validation did not cover strict physical-sleep deadline handling, DeepSeek Harness, or Claude subscription authentication. Independent auditing of Muse browser actions, hours-long stability, and natural login-expiry recovery were also outside that scope. macOS installs with `pip install -e .` in its own environment, without the Windows lockfile.

## Diagnostics and validation

`status` checks paths, versions, and configured capabilities, and under `hub` compares the code the daemon runs with the checkout; actual tasks establish account validity. For failures, read `get_result` and private logs. For `delivery_unknown`, inspect the original Muse session before sending again.

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
# CI-equivalent check of one commit in a detached worktree, test modules in parallel (--jobs, default CPU count)
.\.venv\Scripts\python.exe scripts/check.py HEAD
# Explicit authorization required: this uses real accounts and quota.
.\.venv\Scripts\python.exe scripts/acceptance.py
```

Designs, plans, and retained records live in [docs](docs). Authentication/runtime data are excluded from Git and full logs stay private. Most linked detailed records are in Chinese. Remote cancellation and SSH scheduling were implemented after the early macOS records, with cross-network Windows-to-Mac validation recorded on 2026-10-13. Real-account acceptance scripts consume quota and are outside ordinary automated regression.

## Task modes and permissions

| Executor | Mode | Enforcement |
|---|---|---|
| Claude | `text_only` | Text analysis without tools |
| Claude | `read_only` | Read/Glob/Grep; no writes, commands, or MCP tools |
| Claude | `edit_worktree` | Isolated worktree; Read/Glob/Grep/Edit/Write; no commands or OS sandbox |
| Antigravity | `read_only` | Disposable git worktree (or copy) + macOS Seatbelt (`sandbox-exec`, `os_sandbox="seatbelt"` default) denying workspace and `~/.gemini/antigravity-cli` writes plus `~/.ssh`/`~/.aws`/`~/.gnupg` reads; without OS sandbox (`os_sandbox="off"` or non-macOS), write restrictions are not enforced and the original repo remains reachable via absolute paths |
| Antigravity | `edit_worktree` | Hub git worktree + macOS Seatbelt (`sandbox-exec`, default-deny writes except worktree, per-task `TMPDIR`, devices, and task branch git metadata/objects; denies `~/.gemini/antigravity-cli`, `.git` `config`/`hooks`/`info`/other branches, and `~/.ssh`/`~/.aws`/`~/.gnupg` reads); without OS sandbox (`os_sandbox="off"` or non-macOS), write scope is not enforced |
| Antigravity | `delegate` | Plain print; permissions unenforced (not wrapped in Seatbelt) |
| Codex | `read_only` | Codex read-only sandbox |
| Codex | `edit_worktree` | Codex workspace-write sandbox and isolated worktree |
| Muse | `delegate` | Muse/client permissions; no Hub-enforced read-only guarantee |

`list_agents` describes `enforced_by`, `enforced`, `allows_write`, `allows_commands`, and `os_sandbox` per mode; the long per-mode `scope_note` is included only with `list_agents(verbose=true)` (CLI `agent-hub status` always shows it). `submit_task`, `get_task`, and `get_result` also return `permissions` with the same flags but without `scope_note`; the stored task record keeps the full policy. `enforced` refers to the stated executor restriction, not equivalent isolation across executors. Muse write/command flags describe possible actions, not client authorization.

Historical records and request idempotency are retained. Old Claude `read_only` tasks continue as `text_only`; old Muse `read_only` tasks cannot continue and require a newly scoped `delegate` task. Successful execution still requires checking files or external results. For updates, see [Waiting for tasks](#waiting-for-tasks).

## HubGateway v1 (service version 0.3.1)

`get_capabilities()` and `get_artifact(artifact_id)` expose capabilities and registered artifacts. Public `submit_task` requires `work_item_id` from `create_work_item` (default title “工作项”; optional `acceptance`). Templates: `Client.software_dashboard_acceptance()` (tests/ui/review content_review) and `Client.conversation_acceptance()` (`policy=no_extra`); development/rework inherit, review does not; `continue_task.acceptance` overrides only the new child. Missing work_item_id → `WORK_ITEM_REQUIRED`, never a silent root. Review/rework also need `related_task_id` in the same work item. Use `link_task` for explicit historical association (metadata only). GET-only `reconcile_task` requires an adapter implementing `reconcile` and persisted accepted delivery, baseline and session ID. Built-in Muse and SSH Remote do not support it. Keep the original task ID, verify remotely and do not resend. Optional `submit_task.context` participates in the idempotency hash in full. Original task `state` is retained alongside `gateway_state`, `execution_uncertain`, `errors`, and `media_artifacts`; interrupted/delivery_unknown map to gateway_state `unknown`, not definitive failure. See the [Gateway handoff](docs/HubGateway-v1-实现交接.md) and [server contract](docs/HubGateway-v1-服务端实施约定.md).

## Muse human intervention

Muse may report nonterminal `waiting_for_user` for human verification, login, or approval. `get_task`, `get_result`, and `wait_for_task` expose an `intervention` containing its ID, reason, message, Muse session ID, and deadline; `ready` stays `false`. A wait returns early with `needs_user=true`, `timed_out=false`. Stop polling and ask the user to handle the original Muse session.

Only after explicit user confirmation, call `resume_task(request_id, task_id, intervention_id)`. It resumes the original task/session without a child task; each intervention delivers at most one continuation even with different request IDs. Query the original task afterward. Do not resubmit or call `continue_task` on the waiting task. `acknowledged=true` confirms local registration, not a verified final answer.

Each task has a total human-wait budget of 15 minutes. Normal execution time is paused during intervention and resumes with its remaining budget. Human-wait expiry, cancellation, and service stop use original-session interruption with independent stop verification. Uncertain stopping retains the lock without automatically resending. If Muse finishes after the user acts in the browser, the original task result can also be collected.

Detection prioritizes the prompted `[HUB_WAIT:<task_id>:human_verification|login|approval]` marker, with conservative detection of explicit blockers in the latest assistant message and recorded `evidence`. Native structured intervention fields are not verified. This is not general browser-state detection; manual inspection may be necessary when the model does not report a blocker. The Hub does not perform human verification.

Follow the update procedure under [Waiting for tasks](#waiting-for-tasks) to discover `record_activity`, `resume_task` and updated wait definitions. Running workers are not hot-upgraded. SSH intervention passthrough was outside the recorded implementation stage. Gateway media validation covers `text.review/deepseek-flash[1m]` and `image.generate/muse:auto`; the latter is a default route with an unknown underlying model and covers one PNG without a reference image.

## Independent task verification (phase 1)

`submit_task` accepts an `acceptance` object (criteria kinds include `file_exists`, `sha256`, `artifact_required`, and `content_review`). Execution state and the Gateway contract stay distinct from `verification` and `work_status`; `ready=true` only means execution ended. Use `get_work_item`, `verify_task`, and authenticated local RPC for human judgment—not MCP or SSH:

```sh
python -m agent_hub show TASK_ID --data-dir /path/to/private-data
python -m agent_hub rpc record_verification --data-dir /path/to/private-data --arguments '{"request_id":"review-1","task_id":"TASK_ID","verifier_id":"human","decision":"pass","reason":"Manually checked"}'
```

Configure verification scan/shutdown budgets in the data directory's `config.json` (defaults below). See the [verification design](docs/2026-10-12-verification-phase1-design.md) for ranges, attempt chains, and MediaFlow/`record_external_verification` boundaries.

```json
{"verification":{"max_files":1000,"max_bytes":268435456,"max_entries":5000,"max_seconds":10,"join_seconds":20}}
```

## Workbench and controllers (phase 2)

Codex, Claude, and Antigravity map structured output to execution events; narrated progress is not verification evidence. The local workbench is `http://127.0.0.1:PORT/work/TASK_ID` (Bearer session cookie, then `/events` and `/snapshot`). The `hub_work_<port>` cookie is valid for 8 hours, and the workbench still accepts the legacy name `hub_work`. The `/snapshot` response sets `Cache-Control: no-store` and omits session data, workspace paths, and controller leases. Keep the management token out of command-line arguments.

Controllers claim with `claim_controller` and pass `controller_id`/`controller_epoch` on subsequent mutation calls; `switch_executor` hands off a terminal attempt without reusing the native session. Bounded automatic rework uses `{"verification":{"max_auto_rework":2}}` (0–5). `content_review` criteria stay `needs_review` until the controller records a verdict with `record_verification`; automatic content review (`acceptance.review`) was removed on 2026-12-19 because no workflow used it.

Submit external checks through authenticated local RPC by sending the JSON below on stdin to `python -m agent_hub rpc record_external_verification --data-dir DATA_DIR --arguments -`. Each check must reference an existing criterion and evidence registered for that attempt.

```json
{"request_id":"media-check-1","task_id":"TASK_ID","verifier_id":"media-project-checker","controller_id":"orchestrator","controller_epoch":1,"checks":[{"criterion_id":"dimensions","outcome":"pass","reason":"The external project verified the required dimensions","evidence":["REGISTERED_ARTIFACT_ID"]}]}
```

## Nodes and artifact transfer (phase 3)

`list_nodes` exposes node declarations; optional `submit_task.node_id` selects a declared node, otherwise existing routing applies. Cross-host `get_artifact` may return `transfer_required`; authenticated local Bearer RPC alone exposes `transfer_artifact`. Sender-side `file_exists`/`sha256`/`artifact_required` on SSH/Remote tasks stay `inconclusive` because remote workspaces are outside local verification. Configure receive quotas with:

```json
{"artifact_transfer":{"max_received_bytes":1073741824,"max_received_files":10000}}
```

The receiver returns `ARTIFACT_QUOTA_EXCEEDED` without issuing a success receipt if a new transfer would exceed its total byte, file count, or receipt count limit. Details, receipts, and quotas are in the [verification design](docs/2026-10-12-verification-phase1-design.md) and [Gateway handoff](docs/HubGateway-v1-实现交接.md). See [SSH and Tailscale](#ssh-and-tailscale) for network configuration.

## Historical validation

These records describe specific dates, platforms, and source baselines. Editing these READMEs does not rerun any recorded live validation; current behavior and tool counts follow the operational sections and source. Unverified macOS scope is summarized under [Executor limitations](#executor-limitations).

- **2026-10-13:** Windows and macOS on separate networks completed Windows-to-Mac Hub tasks through Tailscale and standard SSH for Codex, Claude, Muse, Grok, and Cursor. SSH transport fixes are in `5ca9724`. The Hub does not manage Tailscale or listen publicly.
- **2026-10-12:** opt-in Claude content review was integrated after baseline `16110f2` (removed on 2026-12-19, never used in production). Verification phases 1–3 correspond to `08f0542`, `b495f73`, and `807ed0c`. The recorded macOS full run covered 287 tests, with one Windows ACL skip; 28 tests targeted automatic review. For RPC access, see [human judgment](#independent-task-verification-phase-1), [external verification](#workbench-and-controllers-phase-2), and [artifact transfer](#nodes-and-artifact-transfer-phase-3).
- **Recorded live review chains:** Cursor CLI execution plus Claude CLI review covered direct pass, fail/rework/pass, and stopping at `max_auto_rework=1`, without orchestrator continuation or manual verification writes. Headless Chrome matched workbench/API state. Private evidence is under `~/.agent-hub/auto-review-20261012/real-chain-summary.json` (direct pass: run-173812; rework/cap: run-174333). Earlier failures remain preserved: run-172722 hit a registration TypeError; a run-173812 rework chain hit ECONNRESET and was rerun. These results validate those chains and fail-closed handling, not universal model output correctness.
- **Windows validation scope:** recorded Windows core regression and greetings through six entry points used a 259-test baseline that predates automatic review integration. Windows live automatic-review chains, Muse verification writeback, and a non-headless GUI workbench were not covered there. The later cross-network test does not validate those features.
- **2026-10-11:** Windows v1/macOS integration and bidirectional Cursor CLI/Grok Bot tasks/continuation were recorded. The 129-test run had 128 passes and one Windows ACL skip (49.332 seconds), with 11 MCP tools at that stage. Windows entries from 10-09/10-10 were later supplemented by the 10-12 record.
- **Muse cancellation and SSH scheduling:** original-session cancellation, deadline interruption, and normal daemon exit were exercised in a dedicated session. The 10-11 SSH test used two isolated Hubs; actual cross-network validation followed on 10-13.

## Pruning old task data

Events, result files, logs and task worktrees only grow. `agent-hub prune` is a manual command; by default it only lists what it would do:

```bash
agent-hub prune --older-than 30                    # preview groups finished more than 30 days ago
agent-hub prune --older-than 30 --apply            # delete
agent-hub prune --older-than 30 --apply --vacuum   # delete, then compact tasks.db
```

- **Unit**: related tasks (continuations, reworks, reviews, one work item) form a group, and the whole group must qualify.
- **Skipped**: any unfinished task, activity newer than `--older-than` days, verification not settled (awaiting, verifying, needs review, rework required), or an `edit_worktree` worktree with uncommitted or untracked changes. Each skipped group is listed with its reason under `skipped`.
- **Removed**: every event except `state`, result files under `results/`, log directories under `logs/`, and clean task worktrees with their `hub/<task id>` branch (a branch with unmerged commits is kept and reported as a warning).
- **Kept**: task records, all `state` events, verification records and idempotency receipts, so history lookups and replayed requests still work. After pruning, `get_result` reports the result file as unavailable and the timeline no longer shows message or tool events.
- It reads and writes `tasks.db` directly (WAL mode), so it may run while the daemon is up; `--vacuum` can fail while the database is busy and then reports a warning.
