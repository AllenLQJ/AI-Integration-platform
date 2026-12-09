"""Antigravity CLI (agy) adapter — mode routing mirrors Codex/Cursor."""
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

from .base import CLI
from ..models import HubError
from ..seatbelt import (
    build_seatbelt_profile,
    resolve_git_context,
    seatbelt_available,
    seatbelt_unavailable_reason,
    task_tmpdir_path,
    wrap_command,
)
from ..workspaces import run_safe_git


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


class Antigravity(CLI):
    """Hub executor for Google Antigravity CLI.

    Mode routing (Codex/Cursor equivalent):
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
    # Codex exposes read_only + edit_worktree (+ continue). Keep delegate for
    # chat-style Hub tasks that already worked before the adapter existed.
    capabilities = ['read_only', 'edit_worktree', 'delegate']

    def __init__(self, executable, env=None, args=None, *, model=None, os_sandbox='seatbelt'):
        if model is not None and (not isinstance(model, str) or not model.strip()):
            raise HubError('INVALID_CONFIG', 'Antigravity model 必须为非空字符串')
        if os_sandbox is None:
            os_sandbox = 'seatbelt'
        if not isinstance(os_sandbox, str) or os_sandbox not in {'seatbelt', 'off'}:
            raise HubError('INVALID_CONFIG', 'Antigravity os_sandbox 必须为 seatbelt 或 off')
        self.model = model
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
        super().__init__(executable, merged)
        if args is not None and (not isinstance(args, list) or any(not isinstance(a, str) for a in args)):
            raise ValueError('Antigravity args must be a string list')
        self.args = list(args or [])

    def seatbelt_active(self):
        return self.os_sandbox == 'seatbelt' and seatbelt_available()

    def _seatbelt_disabled_reason(self):
        if self.os_sandbox == 'off':
            return 'os_sandbox=off'
        reason = seatbelt_unavailable_reason() or 'unavailable'
        return f'os_sandbox=seatbelt unavailable ({reason}); fell back to off'

    def _task_tmpdir(self, task, *, create=False):
        existing = task.get('_sandbox_tmpdir')
        if existing:
            path = Path(existing)
            if create:
                path.mkdir(parents=True, exist_ok=True, mode=0o700)
                try:
                    path.chmod(0o700)
                except OSError:
                    pass
            return path
        task_id = task.get('id')
        if task_id:
            key = f"{task.get('mode', '')}\0{task_id}"
        else:
            key = f"{task.get('mode', '')}\0{Path(task['workspace']).resolve()}"
        return task_tmpdir_path('agent-hub-antigravity', key, create=create)

    def _seatbelt_profile(self, task, tmpdir):
        mode = task['mode']
        workspace_writable = mode == 'edit_worktree'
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
            extra_write_subpaths=(Path.home() / '.gemini' / 'antigravity-cli',),
            git_context=git_context,
        )

    def permission_policy(self, mode):
        if mode == 'delegate':
            return {
                'enforced_by': 'antigravity_delegate',
                'enforced': False,
                'allows_file_read': True,
                'allows_write': None,
                'allows_commands': None,
                'os_sandbox': False,
                'workspace': 'original',
                'scope_note': 'delegate print mode; Hub does not enforce tool permissions',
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
                    'workspace': 'original',
                    'scope_note': (
                        'read_only runs in a disposable git worktree (or copy) wrapped in '
                        'macOS Seatbelt (sandbox-exec) with workspace writes denied; only '
                        'per-task TMPDIR, required devices, and ~/.gemini/antigravity-cli '
                        'are writable, and ~/.ssh, ~/.aws, ~/.gnupg reads are denied'
                    ),
                }
            return {
                'enforced_by': 'antigravity_disposable_worktree',
                'enforced': True,
                'allows_file_read': True,
                'allows_write': False,
                'allows_commands': True,
                'os_sandbox': False,
                'workspace': 'original',
                'scope_note': (
                    'read_only runs in a disposable git worktree (or copy) with '
                    '--dangerously-skip-permissions; the original directory is not modified ('
                    + self._seatbelt_disabled_reason() + ')'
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
                'workspace': 'git_worktree',
                'scope_note': (
                    'edit_worktree runs in a Hub git worktree wrapped in macOS Seatbelt '
                    '(sandbox-exec): writes are restricted to the worktree, per-task TMPDIR, '
                    'required devices, ~/.gemini/antigravity-cli, and task branch git '
                    'metadata/objects; .git config/hooks/info/other branches and ~/.ssh, '
                    '~/.aws, ~/.gnupg reads are denied'
                ),
            }
        return {
            'enforced_by': 'antigravity_worktree_without_os_sandbox',
            'enforced': True,
            'allows_file_read': True,
            'allows_write': True,
            'allows_commands': True,
            'os_sandbox': False,
            'workspace': 'git_worktree',
            'scope_note': (
                'edit_worktree uses Hub git worktree + --dangerously-skip-permissions '
                'without OS sandbox (' + self._seatbelt_disabled_reason() + ')'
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
            '--output-format', 'text',
            '--add-dir', task['workspace'],
        ]
        if task.get('resume_session'):
            args += ['--conversation', task['resume_session']]
        if mode in {'read_only', 'edit_worktree'} and self.seatbelt_active():
            tmpdir = self._task_tmpdir(task, create=False)
            profile = self._seatbelt_profile(task, tmpdir)
            return wrap_command(args, profile)
        return args

    def parse(self, output):
        text = (output or '').rstrip('\r\n')
        if not text.strip():
            raise HubError('INVALID_OUTPUT', 'Antigravity returned empty output')
        return {'answer': text}

    def _prepare_readonly_workspace(self, original):
        """Return (workspace_path, cleanup_callable) that must not touch *original*."""
        original = Path(original).resolve()
        tmp = Path(tempfile.mkdtemp(prefix='agy-ro-'))
        git_dir = original / '.git'
        if git_dir.exists():
            try:
                run_safe_git(
                    original, 'worktree', 'add', '--detach', str(tmp), 'HEAD',
                    timeout=60, check=True,
                )
            except (HubError, OSError, subprocess.SubprocessError) as error:
                shutil.rmtree(tmp, ignore_errors=True)
                raise HubError('INVALID_WORKSPACE', 'Antigravity read_only worktree failed: ' + str(error)) from None

            def cleanup():
                try:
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
        if not self.seatbelt_active():
            return CLI.run(self, task, cancel, event)
        tmpdir = self._task_tmpdir(task, create=True)
        try:
            env = dict(self.env, TMPDIR=str(tmpdir))
            isolated = Antigravity(
                self.resolve_executable(),
                env,
                self.args,
                model=self.model,
                os_sandbox=self.os_sandbox,
            )
            run_task = dict(task, _sandbox_tmpdir=str(tmpdir))
            return CLI.run(isolated, run_task, cancel, event)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def run(self, task, cancel, event):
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
