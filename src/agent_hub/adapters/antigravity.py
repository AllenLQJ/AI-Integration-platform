"""Antigravity CLI (agy) adapter — mode routing mirrors Codex."""
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from . import base as adapter_base
from .base import CLI
from ..models import HubError
from ..seatbelt import (
    _sbpl_quote,
    build_seatbelt_profile,
    create_task_tmpdir,
    reject_preexisting_hardlinks,
    resolve_git_context,
    seatbelt_available,
    seatbelt_unavailable_reason,
    task_tmpdir_path,
    validated_lexical_allow_path,
    wrap_command,
)
from ..workspaces import git_common_dir, run_safe_git, worktree_admin_lock


def _load_agy_env(path):
    """Parse KEY=VALUE lines from agy.env (no shell). Missing file → {}."""
    env = {}
    try:
        text = Path(path).read_text(encoding='utf-8')
    except OSError:
        return env
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, _, value = line.partition('=')
        key = key.strip()
        if key:
            env[key] = value.strip().strip('"').strip("'")
    return env


# agy writes these while a turn is running (both read_only and edit_worktree).
# The parent ~/.gemini/antigravity-cli directory stays denied: settings.json,
# bin/, and every other path there are not in this list. SBPL is last-match-wins;
# these rules are allows on top of the default deny, so unmatched paths stay denied.
_AGY_RUNTIME_SUBDIRS = ('brain', 'presence', 'log')
_AGY_SUMMARY_BASENAME = 'jetbox_summaries_proto.pb'
_AGY_SUMMARY_SIDECARS = ('-journal', '-wal', '-shm')


def _agy_cli_dir():
    return Path.home() / '.gemini' / 'antigravity-cli'


_AGY_SHARED_STATE_LIMIT = (
    '已知限制: agy 没有可配置状态目录（agy --help 与二进制中均无）；'
    'brain/、presence/、log/ 与摘要库为所有 agy 会话共享，任务可改写其他会话的命令输出、锁、日志与摘要。'
    '缓解：不信任执行器自述的检查结果，代跑检查以 Hub/总控直接运行命令的结果为准；'
    '不要用伪造 HOME 等方式绕开。'
)


def _validated_agy_write_rules():
    """Lstat agy state paths and return SBPL allows for lexical paths only.

    ``_path_variants`` would also allow the realpath, which is the symlink
    target. These rules use only the normalized path that just passed lstat.
    """
    root = os.path.normpath(os.path.abspath(str(_agy_cli_dir())))
    rules = []
    for name in _AGY_RUNTIME_SUBDIRS:
        directory = validated_lexical_allow_path(os.path.join(root, name), root=root, kind='dir')
        reject_preexisting_hardlinks(directory)
        rules.append(f'(subpath {_sbpl_quote(directory)})')
    literals = [_AGY_SUMMARY_BASENAME]
    literals.extend(_AGY_SUMMARY_BASENAME + suffix for suffix in _AGY_SUMMARY_SIDECARS)
    for name in literals:
        path = validated_lexical_allow_path(os.path.join(root, name), root=root, kind='file')
        rules.append(f'(literal {_sbpl_quote(path)})')
    pattern = '^' + re.escape(root) + r'/jetbox_summaries_proto\.pb\.[^/]+\.tmp$'
    if '"' in pattern or '\n' in pattern or '\r' in pattern or '\x00' in pattern:
        raise HubError('INVALID_WORKSPACE', 'Seatbelt summary regex contains invalid characters')
    # #"..." is a raw SBPL string: one backslash from re.escape must be kept as-is.
    rules.append(f'(regex #"{pattern}")')
    return tuple(rules)


def _antigravity_quota_pool(model):
    if not isinstance(model, str):
        return None
    lower = model.strip().lower()
    if lower.startswith('gemini-'):
        return 'antigravity_gemini'
    if lower.startswith(('claude-', 'gpt-')):
        return 'antigravity_claude_gpt'
    return None


class Antigravity(CLI):
    """Hub executor for Google Antigravity CLI.

    Mode routing (Codex equivalent):
      read_only     → disposable git worktree (or copy) + ``--dangerously-skip-permissions``
                      so the model may use tools, but the original tree is untouched
                      (agy ``--mode plan`` hangs headless on write-oriented prompts)
      edit_worktree → ``--dangerously-skip-permissions`` (Hub isolates via git worktree)
      delegate      → plain ``-p`` print (no forced write / plan)

    Credentials live in the system keyring and need DISPLAY/DBUS; those are
    merged from ``~/.agent-hub/agy.env`` (or AGENT_HUB_AGY_ENV) into the process
    environment at construction time. USER/LOGNAME/TERM are also injected because
    Hub's process env whitelist omits them and agy hangs headless without USER.
    """

    remote_cancel = False
    cancel_scope = 'remote_session'
    quota_provider = 'antigravity'
    # read_only runs in a disposable worktree/copy and never writes the original directory.
    readonly_workspace_copy = True
    # Codex exposes read_only + edit_worktree (+ continue). Keep delegate for
    # chat-style Hub tasks that already worked before the adapter existed.
    capabilities = ['read_only', 'edit_worktree', 'delegate']

    def __init__(self, executable, env=None, args=None, *, model=None, os_sandbox=None,
                 env_passthrough=None, git_guard_dir=None, container_isolation=None):
        if model is not None and (not isinstance(model, str) or not model.strip()):
            raise HubError('INVALID_CONFIG', 'Antigravity model 必须为非空字符串')
        if container_isolation is not None:
            if os_sandbox == 'seatbelt':
                raise HubError(
                    'INVALID_CONFIG',
                    'Antigravity 不能同时启用 isolation.kind=container 与 os_sandbox=seatbelt',
                )
            if os_sandbox is None:
                os_sandbox = 'off'
        elif os_sandbox is None:
            os_sandbox = 'seatbelt'
        if not isinstance(os_sandbox, str) or os_sandbox not in {'seatbelt', 'off'}:
            raise HubError('INVALID_CONFIG', 'Antigravity os_sandbox 必须为 seatbelt 或 off')
        self.model = model
        self.quota_pool = _antigravity_quota_pool(model)
        self.os_sandbox = os_sandbox
        merged = dict(env or {})
        agy_env_path = os.environ.get('AGENT_HUB_AGY_ENV', str(Path.home() / '.agent-hub' / 'agy.env'))
        for key, value in _load_agy_env(agy_env_path).items():
            merged.setdefault(key, value)
        path = merged.get('PATH') or os.environ.get('PATH', '/usr/bin:/bin')
        local_bin = str(Path.home() / '.local' / 'bin')
        if local_bin not in path.split(os.pathsep):
            merged['PATH'] = local_bin + os.pathsep + path
        try:
            import pwd
            login = pwd.getpwuid(os.getuid()).pw_name
        except (ImportError, AttributeError, KeyError):
            login = os.environ.get('USER') or os.environ.get('LOGNAME') or os.environ.get('USERNAME') or 'box'
        merged.setdefault('USER', os.environ.get('USER') or login)
        merged.setdefault('LOGNAME', os.environ.get('LOGNAME') or login)
        merged.setdefault('TERM', os.environ.get('TERM') or 'dumb')
        runtime = os.environ.get('XDG_RUNTIME_DIR')
        if not runtime and hasattr(os, 'getuid'):
            cand = f'/run/user/{os.getuid()}'
            if Path(cand).is_dir():
                runtime = cand
        if runtime:
            merged.setdefault('XDG_RUNTIME_DIR', runtime)
        super().__init__(
            executable,
            merged,
            env_passthrough=env_passthrough,
            git_guard_dir=git_guard_dir,
            container_isolation=container_isolation,
        )
        if args is not None and (not isinstance(args, list) or any(not isinstance(a, str) for a in args)):
            raise ValueError('Antigravity args must be a string list')
        self.args = list(args or [])

    def seatbelt_active(self):
        if getattr(self, 'container_isolation', None) is not None:
            return False
        return self.os_sandbox == 'seatbelt' and seatbelt_available()

    def _seatbelt_disabled_reason(self):
        if self.os_sandbox == 'off':
            return 'os_sandbox=off'
        reason = seatbelt_unavailable_reason() or 'unavailable'
        return f'os_sandbox=seatbelt unavailable ({reason}); fell back to off'

    def _task_tmpdir(self, task):
        existing = task.get('_sandbox_tmpdir')
        if existing:
            return Path(existing)
        task_id = task.get('id')
        if task_id:
            key = f"{task.get('mode', '')}\0{task_id}"
        else:
            key = f"{task.get('mode', '')}\0{Path(task['workspace']).resolve()}"
        return task_tmpdir_path('agent-hub-antigravity', key, create=False)

    def _seatbelt_profile(self, task, tmpdir):
        mode = task['mode']
        workspace_writable = mode == 'edit_worktree'
        try:
            git_context = resolve_git_context(
                task['workspace'],
                gitdir=task.get('workspace_gitdir'),
                commondir=task.get('workspace_commondir'),
                branch=task.get('workspace_branch'),
            )
            return build_seatbelt_profile(
                workspace=task['workspace'],
                tmpdir=tmpdir,
                workspace_writable=workspace_writable,
                extra_write_rules=_validated_agy_write_rules(),
                git_context=git_context,
            )
        except HubError as error:
            if error.code == 'SANDBOX_UNAVAILABLE':
                raise
            raise HubError('SANDBOX_UNAVAILABLE', f'Seatbelt profile generation failed: {error}') from None
        except (OSError, ValueError) as error:
            raise HubError('SANDBOX_UNAVAILABLE', f'Seatbelt profile generation failed: {error}') from None

    def permission_policy(self, mode):
        if mode == 'delegate':
            return {
                'enforced_by': 'antigravity_delegate',
                'enforced': False,
                'allows_file_read': True,
                'allows_write': None,
                'allows_commands': None,
                'os_sandbox': False,
                'network_isolated': False,
                'workspace': 'original',
                'scope_note': 'delegate print mode; Hub does not enforce tool or network permissions. ' + self._exec_guard_note(),
            }
        active = self.seatbelt_active()
        if mode == 'read_only':
            if active:
                return {
                    'enforced_by': 'antigravity_seatbelt_and_disposable_worktree',
                    'enforced': True,
                    'allows_file_read': True,
                    'allows_write': False,
                    'allows_commands': True,
                    'os_sandbox': True,
                    'network_isolated': False,
                    'workspace': 'original',
                    'scope_note': (
                        'read_only runs in a disposable git worktree (or copy) wrapped in '
                        'macOS Seatbelt (sandbox-exec): workspace writes are denied; outbound network '
                        'remains allowed (network_isolated=False); agy runtime '
                        'writes are limited to ~/.gemini/antigravity-cli/{brain,presence,log} and '
                        'jetbox_summaries_proto.pb (plus -journal/-wal/-shm and .*.tmp); '
                        'settings.json, bin/, and every other path under that directory stay denied; '
                        'only per-task TMPDIR and required devices are otherwise writable, and '
                        '~/.ssh, ~/.aws, ~/.gnupg (including symlink targets) reads are denied. '
                        + _AGY_SHARED_STATE_LIMIT + ' ' + self._exec_guard_note()
                    ),
                }
            return {
                'enforced_by': 'antigravity_disposable_worktree_without_os_sandbox',
                'enforced': False,
                'allows_file_read': True,
                'allows_write': True,
                'allows_commands': True,
                'os_sandbox': False,
                'network_isolated': False,
                'workspace': 'original',
                'scope_note': (
                    'read_only runs in a disposable git worktree (or copy) with '
                    '--dangerously-skip-permissions without OS sandbox; write and network restrictions '
                    'are NOT enforced and the process can still write to the original '
                    'repository or other paths via absolute paths ('
                    + self._seatbelt_disabled_reason() + '). '
                    + _AGY_SHARED_STATE_LIMIT + ' ' + self._exec_guard_note()
                ),
            }
        if active:
            return {
                'enforced_by': 'antigravity_seatbelt_and_worktree',
                'enforced': True,
                'allows_file_read': True,
                'allows_write': True,
                'allows_commands': True,
                'os_sandbox': True,
                'network_isolated': False,
                'workspace': 'git_worktree',
                'scope_note': (
                    'edit_worktree runs in a Hub git worktree wrapped in macOS Seatbelt '
                    '(sandbox-exec): outbound network remains allowed (network_isolated=False); '
                    'writes are restricted to the worktree, per-task TMPDIR, '
                    'required devices, task branch git metadata/objects, and agy runtime paths '
                    '~/.gemini/antigravity-cli/{brain,presence,log} plus jetbox_summaries_proto.pb '
                    '(and -journal/-wal/-shm and .*.tmp); settings.json, bin/, and every other path '
                    'under that directory stay denied; .git config/hooks/info/other branches are denied; '
                    'reads of ~/.ssh, ~/.aws, ~/.gnupg (including symlink targets) are denied; '
                    'known limitation: the shared git object store stays writable. '
                    + _AGY_SHARED_STATE_LIMIT + ' ' + self._exec_guard_note()
                ),
            }
        return {
            'enforced_by': 'antigravity_worktree_without_os_sandbox',
            'enforced': False,
            'allows_file_read': True,
            'allows_write': True,
            'allows_commands': True,
            'os_sandbox': False,
            'network_isolated': False,
            'workspace': 'git_worktree',
            'scope_note': (
                'edit_worktree runs in a Hub git worktree with --dangerously-skip-permissions '
                'without OS sandbox; write scope and network restrictions are NOT enforced and the process '
                'can still write to the original repository or other paths via absolute paths ('
                + self._seatbelt_disabled_reason() + '). '
                + _AGY_SHARED_STATE_LIMIT + ' ' + self._exec_guard_note()
            ),
        }

    def version_command(self):
        return [self.executable, '--version']

    def command(self, task):
        mode = task['mode']
        args = [self.executable, *self.args]
        if self.model is not None:
            args += ['--model', self.model]
        if mode == 'read_only':
            # Disposable tree (see run()) provides isolation; skip-permissions avoids
            # headless approval hangs that agy --mode plan hits on write-oriented prompts.
            args += ['--dangerously-skip-permissions']
        elif mode == 'edit_worktree':
            args += ['--dangerously-skip-permissions']
        elif mode != 'delegate':
            raise HubError('UNSUPPORTED_MODE', 'Antigravity does not support ' + str(mode))
        args += [
            '-p', task['prompt'],
            '--output-format', 'stream-json',
            '--add-dir', task['workspace'],
        ]
        if task.get('resume_session'):
            args += ['--conversation', task['resume_session']]
        if mode in {'read_only', 'edit_worktree'} and self.seatbelt_active():
            profile = task.get('_sandbox_profile')
            if profile is None:
                tmpdir = self._task_tmpdir(task)
                profile = self._seatbelt_profile(task, tmpdir)
            return wrap_command(args, profile)
        return args

    def parse(self, output):
        """Read the final stream-json result; live steps were already emitted as events.

        Plain text (an agy build without stream-json) is still accepted as the answer.
        """
        text = (output or '').rstrip('\r\n')
        if not text.strip():
            raise HubError('INVALID_OUTPUT', 'Antigravity returned empty output')
        result, structured = None, False
        # Split on newline only: str.splitlines() also breaks on U+2028/U+2029, which
        # agent text may contain unescaped inside a JSON record.
        for line in text.split('\n'):
            try:
                record = json.loads(line.rstrip('\r'))
            except ValueError:
                continue
            if isinstance(record, dict) and record.get('event') in {'init', 'step_update', 'result'}:
                structured = True
                if record.get('event') == 'result' and isinstance(record.get('result'), dict):
                    result = record['result']
        if not structured:
            return {'answer': text}
        if result is None:
            raise HubError('INVALID_OUTPUT', 'Antigravity stream ended without a result record')
        if result.get('status') != 'SUCCESS':
            raise HubError('CLI_FAILED', 'Antigravity 回合未成功: ' + str(result.get('status'))[:100],
                           {'agy_status': str(result.get('status'))[:100]})
        answer = result.get('response') if isinstance(result.get('response'), str) else ''
        if not answer.strip():
            raise HubError('INVALID_OUTPUT', 'Antigravity returned an empty response')
        parsed = {'answer': answer.rstrip('\r\n')}
        usage = result.get('usage')
        if isinstance(usage, dict):
            parsed['usage'] = {k: v for k, v in usage.items() if type(v) is int}
        return parsed

    def _prepare_readonly_workspace(self, original):
        """Return (workspace_path, cleanup_callable) that must not touch *original*."""
        original = Path(original).resolve()
        tmp = Path(tempfile.mkdtemp(prefix='agy-ro-'))
        git_dir = original / '.git'
        if git_dir.exists():
            try:
                common_dir = git_common_dir(original)
                with worktree_admin_lock(common_dir):
                    run_safe_git(
                        original, 'worktree', 'add', '--detach', str(tmp), 'HEAD',
                        timeout=60, check=True,
                    )
            except (HubError, OSError, subprocess.SubprocessError) as error:
                shutil.rmtree(tmp, ignore_errors=True)
                raise HubError('INVALID_WORKSPACE', 'Antigravity read_only worktree failed: ' + str(error)) from None

            def cleanup():
                try:
                    with worktree_admin_lock(common_dir):
                        run_safe_git(original, 'worktree', 'remove', '--force', str(tmp), timeout=60)
                except (HubError, OSError, subprocess.SubprocessError):
                    pass
                shutil.rmtree(tmp, ignore_errors=True)
            return str(tmp), cleanup

        # Non-git: full copy (follow Hub's "original untouched" contract).
        try:
            shutil.copytree(original, tmp, dirs_exist_ok=True, symlinks=True,
                            ignore=shutil.ignore_patterns('.git'))
        except OSError as error:
            shutil.rmtree(tmp, ignore_errors=True)
            raise HubError('INVALID_WORKSPACE', 'Antigravity read_only copy failed: ' + str(error)) from None

        def cleanup():
            shutil.rmtree(tmp, ignore_errors=True)
        return str(tmp), cleanup

    def _run_with_seatbelt_tmpdir(self, task, cancel, event):
        if getattr(self, 'container_isolation', None) is not None or not self.seatbelt_active():
            return CLI.run(self, task, cancel, event)
        resolved = self.resolve_executable()
        if not adapter_base.executable_available(resolved):
            raise self.unavailable(resolved, 'not found')
        managed_tmpdir = create_task_tmpdir('agent-hub-antigravity')
        try:
            profile = self._seatbelt_profile(task, managed_tmpdir.path)
            env = dict(self.env, TMPDIR=str(managed_tmpdir.path))
            isolated = Antigravity(
                resolved,
                env,
                self.args,
                model=self.model,
                os_sandbox=self.os_sandbox,
                env_passthrough=self.env_passthrough,
                git_guard_dir=self.git_guard_dir,
                container_isolation=self.container_isolation,
            )
            run_task = dict(
                task,
                _sandbox_tmpdir=str(managed_tmpdir.path),
                _sandbox_profile=profile,
            )
            try:
                return CLI.run(isolated, run_task, cancel, event)
            except HubError as error:
                if error.code == 'AGENT_UNAVAILABLE' and adapter_base.executable_available(resolved):
                    raise HubError(
                        'SANDBOX_UNAVAILABLE',
                        f'Seatbelt sandbox-exec launch failed: {error}',
                    ) from None
                if error.code == 'CLI_FAILED' and 'sandbox-exec:' in str(error):
                    raise HubError(
                        'SANDBOX_UNAVAILABLE',
                        f'Seatbelt sandbox-exec failed: {error}',
                        error.details,
                    ) from None
                raise
        finally:
            managed_tmpdir.cleanup()

    def run(self, task, cancel, event):
        if getattr(self, 'container_isolation', None) is not None:
            return CLI.run(self, task, cancel, event)
        mode = task.get('mode')
        if mode == 'delegate':
            return super().run(task, cancel, event)
        if mode == 'read_only':
            workspace, cleanup = self._prepare_readonly_workspace(task['workspace'])
            try:
                ro_task = dict(task, workspace=workspace)
                ro_task.pop('workspace_gitdir', None)
                ro_task.pop('workspace_commondir', None)
                ro_task.pop('workspace_branch', None)
                return self._run_with_seatbelt_tmpdir(ro_task, cancel, event)
            finally:
                cleanup()
        return self._run_with_seatbelt_tmpdir(task, cancel, event)
