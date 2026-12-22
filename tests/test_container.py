"""Tests for R7-09a container isolation execution backend (fake docker runtime)."""

import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from hub_fixtures import git

from agent_hub.adapters.antigravity import Antigravity
from agent_hub.adapters.base import CLI
from agent_hub.adapters.claude import Claude
from agent_hub.adapters.codex import Codex
from agent_hub.config import adapters as load_adapters
from agent_hub.container import (
    ContainerConfig,
    check_container_runtime,
    clear_preflight_cache,
    make_container_labels,
    parse_container_isolation,
    stop_container,
    validate_extra_ro_mount,
)
from agent_hub.models import HubError


def _write_fake_docker(
    bin_dir,
    log_file,
    *,
    info_rc=0,
    inspect_rc=0,
    info_sleep=0.0,
    run_sleep=0.0,
    run_rc=0,
    run_stdout='{"ok": true}\n',
    kill_rc=0,
    rm_rc=0,
    keep_container_on_rm=False,
    override_inspect_labels=None,
    env_dump_file=None,
):
    """Create a fake `docker` executable that records calls, env, and simulates inspect/kill/rm."""
    script = Path(bin_dir) / 'docker'
    state_file = Path(log_file).with_suffix('.state.json')
    code = f"""#!{sys.executable}
import json, os, sys, time
from pathlib import Path

log_file = Path({str(log_file)!r})
state_file = Path({str(state_file)!r})
env_dump_file = {str(env_dump_file)!r} if {env_dump_file is not None!r} else None
args = sys.argv[1:]
with log_file.open('a', encoding='utf-8') as f:
    f.write(json.dumps(args, ensure_ascii=False) + '\\n')

def load_state():
    if not state_file.exists():
        return {{}}
    try:
        return json.loads(state_file.read_text(encoding='utf-8'))
    except ValueError:
        return {{}}

def save_state(state):
    state_file.write_text(json.dumps(state, ensure_ascii=False), encoding='utf-8')

if not args:
    sys.exit(2)

cmd = args[0]
if cmd == 'info':
    if {info_sleep!r} > 0:
        time.sleep({info_sleep!r})
    if {info_rc!r} != 0:
        sys.stderr.write('Cannot connect to the Docker daemon\\n')
    sys.exit({info_rc!r})

if cmd == 'image' and len(args) >= 2 and args[1] == 'inspect':
    if {inspect_rc!r} != 0:
        sys.stderr.write('No such image\\n')
    sys.exit({inspect_rc!r})

if cmd == 'inspect':
    target = args[-1]
    state = load_state()
    if target not in state:
        sys.stderr.write(f'Error: No such object: {{target}}\\n')
        sys.exit(1)
    labels = {override_inspect_labels!r} if {override_inspect_labels is not None!r} else state[target]
    sys.stdout.write(json.dumps(labels, ensure_ascii=False) + '\\n')
    sys.stdout.flush()
    sys.exit(0)

if cmd == 'run':
    if env_dump_file:
        Path(env_dump_file).write_text(json.dumps(dict(os.environ), ensure_ascii=False), encoding='utf-8')
    cname = None
    labels = {{}}
    i = 1
    while i < len(args):
        if args[i] == '--name' and i + 1 < len(args):
            cname = args[i + 1]
            i += 2
        elif args[i] == '--label' and i + 1 < len(args):
            k, _, v = args[i + 1].partition('=')
            labels[k] = v
            i += 2
        else:
            i += 1
    if cname:
        state = load_state()
        state[cname] = labels
        save_state(state)
    if {run_sleep!r} > 0:
        time.sleep({run_sleep!r})
    sys.stdout.write({run_stdout!r})
    sys.stdout.flush()
    if cname and not {keep_container_on_rm!r}:
        state = load_state()
        state.pop(cname, None)
        save_state(state)
    sys.exit({run_rc!r})

if cmd == 'kill':
    if {kill_rc!r} != 0:
        sys.stderr.write('Error response from daemon: cannot kill container\\n')
    sys.exit({kill_rc!r})

if cmd == 'rm':
    target = args[-1]
    if {rm_rc!r} != 0:
        sys.stderr.write('Error response from daemon: cannot remove container\\n')
        sys.exit({rm_rc!r})
    if not {keep_container_on_rm!r}:
        state = load_state()
        state.pop(target, None)
        save_state(state)
    sys.exit(0)

sys.exit(0)
"""
    script.write_text(code, encoding='utf-8')
    script.chmod(stat.S_IRWXU)
    return script


def _read_calls(log_file):
    if not Path(log_file).exists():
        return []
    return [json.loads(line) for line in Path(log_file).read_text(encoding='utf-8').splitlines() if line.strip()]


class _DummyCLI(CLI):
    def command(self, task):
        return [self.executable, '--prompt', task['prompt']]

    def parse(self, output):
        data = json.loads(output.strip())
        return {'answer': 'ok' if data.get('ok') else 'bad'}


@unittest.skipIf(os.name == 'nt', 'Fake POSIX docker script tests run on POSIX')
class ContainerCommandAndRuntimeTests(unittest.TestCase):
    def setUp(self):
        clear_preflight_cache()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(clear_preflight_cache)
        self.root = Path(self.tmp.name).resolve()
        self.bin_dir = self.root / 'bin'
        self.bin_dir.mkdir()
        self.log_file = self.root / 'docker-calls.jsonl'
        self.log_dir = self.root / 'logs'
        self.log_dir.mkdir()

        # Real git repo + linked worktree to test gitdir/commondir mounts.
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-b', 'main')
        git(self.repo, 'config', 'user.email', 'test@example.com')
        git(self.repo, 'config', 'user.name', 'Test')
        (self.repo / 'a.txt').write_text('hello\n', encoding='utf-8')
        git(self.repo, 'add', 'a.txt')
        git(self.repo, 'commit', '-m', 'init')

        self.wt = self.root / 'wt-1'
        git(self.repo, 'worktree', 'add', '-b', 'hub/task-1', str(self.wt), 'HEAD')

        self.auth_dir = self.root / 'fake-home' / '.codex'
        self.auth_dir.mkdir(parents=True)

    def _run_args_env_keys(self, argv):
        keys = []
        i = 0
        while i < len(argv):
            if argv[i] == '-e' and i + 1 < len(argv):
                keys.append(argv[i + 1])
                i += 2
            else:
                i += 1
        return keys

    def _run_args_mounts(self, argv):
        mounts = []
        i = 0
        while i < len(argv):
            if argv[i] == '--mount' and i + 1 < len(argv):
                mounts.append(argv[i + 1])
                i += 2
            else:
                i += 1
        return mounts

    def _wt_task_meta(self):
        return {
            'workspace_gitdir': str(self.repo / '.git' / 'worktrees' / 'wt-1'),
            'workspace_commondir': str(self.repo / '.git'),
            'workspace_branch': 'hub/task-1',
        }

    def test_edit_worktree_docker_run_flags_mounts_and_stripped_env(self):
        env_dump = self.root / 'docker-env.json'
        _write_fake_docker(self.bin_dir, self.log_file, env_dump_file=env_dump)
        cfg = ContainerConfig(
            runtime='docker',
            image='agent-hub/codex:test',
            network='none',
            memory='4g',
            cpus=2,
            pids_limit=256,
            extra_ro_mounts=(str(self.auth_dir),),
        )
        adapter = _DummyCLI(
            'codex',
            env={'SAFE_FLAG': 'yes', 'OPENAI_API_KEY': 'sk-secret-extra', 'MY_CUSTOM_TOKEN': 'tok-123-secret'},
            env_passthrough=['MY_CUSTOM_TOKEN'],
            container_isolation=cfg,
        )
        task = {
            'id': 'task-edit-42',
            'mode': 'edit_worktree',
            'workspace': str(self.wt),
            **self._wt_task_meta(),
            'prompt': 'fix bug',
            'deadline': time.time() + 30,
            'log_dir': str(self.log_dir),
        }
        host_env = {
            'PATH': str(self.bin_dir) + os.pathsep + os.environ.get('PATH', ''),
            'AWS_SECRET_ACCESS_KEY': 'aws-secret-val',
            'GITHUB_TOKEN': 'ghp-secret-val',
            'SSH_AUTH_SOCK': '/tmp/fake-ssh.sock',
            'OPENAI_API_KEY': 'sk-host-secret',
        }
        with mock.patch.dict(os.environ, host_env, clear=False):
            result = adapter.run(task, threading.Event(), lambda *_: None)

        self.assertEqual(result['answer'], 'ok')
        calls = _read_calls(self.log_file)
        run_calls = [c for c in calls if c and c[0] == 'run']
        self.assertEqual(len(run_calls), 1)
        argv = run_calls[0]

        # Core hardening flags
        self.assertIn('--rm', argv)
        self.assertIn('--read-only', argv)
        self.assertIn('--tmpfs', argv)
        self.assertIn('/tmp:rw,nosuid,nodev', argv)
        self.assertIn('--cap-drop', argv)
        self.assertEqual(argv[argv.index('--cap-drop') + 1], 'ALL')
        self.assertIn('--security-opt', argv)
        self.assertEqual(argv[argv.index('--security-opt') + 1], 'no-new-privileges')
        self.assertEqual(argv[argv.index('--pids-limit') + 1], '256')
        self.assertEqual(argv[argv.index('--memory') + 1], '4g')
        self.assertEqual(argv[argv.index('--cpus') + 1], '2')
        self.assertEqual(argv[argv.index('--network') + 1], 'none')
        self.assertEqual(argv[argv.index('--user') + 1], f'{os.getuid()}:{os.getgid()}')
        self.assertNotIn('--env-file', argv)

        # Container name & identity labels
        cname = argv[argv.index('--name') + 1]
        self.assertTrue(cname.startswith('agent-hub-task-edit-42-'))
        self.assertIn('agent-hub.managed=true', argv)
        self.assertIn('agent-hub.task-id=task-edit-42', argv)
        self.assertIn(f'agent-hub.instance={cname}', argv)

        # Mounts: workspace rw, common dir rw, protected subpaths ro, task gitdir rw AFTER worktrees ro
        ws_real = os.path.realpath(str(self.wt))
        common_real = os.path.realpath(str(self.repo / '.git'))
        wt_gitdir_real = os.path.realpath(str(self.repo / '.git' / 'worktrees' / 'wt-1'))
        auth_real = os.path.realpath(str(self.auth_dir))
        self.assertEqual(argv[argv.index('-w') + 1], ws_real)

        mounts = self._run_args_mounts(argv)
        common_rw = f'type=bind,source={common_real},target={common_real}'
        worktrees_ro = f'type=bind,source={common_real}/worktrees,target={common_real}/worktrees,readonly'
        gitdir_rw = f'type=bind,source={wt_gitdir_real},target={wt_gitdir_real}'
        self.assertIn(f'type=bind,source={ws_real},target={ws_real}', mounts)
        self.assertIn(common_rw, mounts)
        for sub in ('hooks', 'config', 'info', 'worktrees'):
            ro_spec = f'type=bind,source={common_real}/{sub},target={common_real}/{sub},readonly'
            self.assertIn(ro_spec, mounts)
            self.assertLess(mounts.index(common_rw), mounts.index(ro_spec))
        self.assertIn(gitdir_rw, mounts)
        self.assertLess(mounts.index(worktrees_ro), mounts.index(gitdir_rw))
        self.assertIn(f'type=bind,source={auth_real},target={auth_real},readonly', mounts)
        home_real = os.path.realpath(str(Path.home()))
        self.assertFalse(any(f'source={home_real},' in m for m in mounts))

        # Environment: -e KEY only (never values in argv), filtered values injected via subprocess env
        env_keys = self._run_args_env_keys(argv)
        self.assertTrue(all('=' not in k for k in env_keys), f'env value leaked into argv: {env_keys}')
        self.assertIn('SAFE_FLAG', env_keys)
        self.assertIn('MY_CUSTOM_TOKEN', env_keys)
        self.assertIn('TMPDIR', env_keys)
        for secret_key in ('AWS_SECRET_ACCESS_KEY', 'GITHUB_TOKEN', 'SSH_AUTH_SOCK', 'OPENAI_API_KEY'):
            self.assertNotIn(secret_key, env_keys)
        argv_joined = '\n'.join(argv)
        for secret_val in ('tok-123-secret', 'sk-secret-extra', 'sk-host-secret', 'aws-secret-val', 'ghp-secret-val'):
            self.assertNotIn(secret_val, argv_joined)

        docker_proc_env = json.loads(env_dump.read_text(encoding='utf-8'))
        self.assertEqual(docker_proc_env.get('SAFE_FLAG'), 'yes')
        self.assertEqual(docker_proc_env.get('MY_CUSTOM_TOKEN'), 'tok-123-secret')
        self.assertEqual(docker_proc_env.get('TMPDIR'), '/tmp')
        for secret_key in ('AWS_SECRET_ACCESS_KEY', 'GITHUB_TOKEN', 'SSH_AUTH_SOCK', 'OPENAI_API_KEY'):
            self.assertNotIn(secret_key, docker_proc_env)

        # Image and inner command at the tail
        img_idx = argv.index('agent-hub/codex:test')
        self.assertEqual(argv[img_idx + 1:], ['codex', '--prompt', 'fix bug'])

    def test_read_only_mounts_workspace_and_git_readonly(self):
        _write_fake_docker(self.bin_dir, self.log_file)
        cfg = ContainerConfig(runtime='docker', image='agent-hub/codex:test', network='bridge')
        adapter = _DummyCLI('codex', container_isolation=cfg)
        task = {
            'id': 'task-ro-1',
            'mode': 'read_only',
            'workspace': str(self.wt),
            **self._wt_task_meta(),
            'prompt': 'inspect',
            'deadline': time.time() + 30,
            'log_dir': str(self.log_dir),
        }
        with mock.patch.dict(os.environ, {'PATH': str(self.bin_dir) + os.pathsep + os.environ.get('PATH', '')}):
            adapter.run(task, threading.Event(), lambda *_: None)

        run_argv = next(c for c in _read_calls(self.log_file) if c and c[0] == 'run')
        self.assertEqual(run_argv[run_argv.index('--network') + 1], 'bridge')
        ws_real = os.path.realpath(str(self.wt))
        common_real = os.path.realpath(str(self.repo / '.git'))
        wt_gitdir_real = os.path.realpath(str(self.repo / '.git' / 'worktrees' / 'wt-1'))
        mounts = self._run_args_mounts(run_argv)
        self.assertIn(f'type=bind,source={ws_real},target={ws_real},readonly', mounts)
        self.assertIn(f'type=bind,source={common_real},target={common_real},readonly', mounts)
        self.assertIn(f'type=bind,source={wt_gitdir_real},target={wt_gitdir_real},readonly', mounts)

    def test_forged_git_pointer_and_missing_verified_metadata_fail_closed(self):
        _write_fake_docker(self.bin_dir, self.log_file)
        cfg = ContainerConfig(runtime='docker', image='agent-hub/codex:test')
        adapter = _DummyCLI('codex', container_isolation=cfg)

        # 1. Forged .git file pointing to ~/.ssh (no verified task metadata) -> CONTAINER_UNAVAILABLE
        fake_ssh = self.root / 'fake-ssh'
        fake_ssh.mkdir()
        forged_ws = self.root / 'forged-ws'
        forged_ws.mkdir()
        (forged_ws / '.git').write_text(f'gitdir: {fake_ssh}\n', encoding='utf-8')

        for mode in ('read_only', 'edit_worktree'):
            task = {
                'id': f'forged-{mode}',
                'mode': mode,
                'workspace': str(forged_ws),
                'prompt': 'inspect',
                'deadline': time.time() + 30,
                'log_dir': str(self.log_dir),
            }
            with (
                mock.patch.dict(os.environ, {'PATH': str(self.bin_dir) + os.pathsep + os.environ.get('PATH', '')}),
                self.assertRaises(HubError) as ctx,
            ):
                adapter.run(task, threading.Event(), lambda *_: None)
            self.assertEqual(ctx.exception.code, 'CONTAINER_UNAVAILABLE')

        # 2. Forged .git symlink pointing to ~/.ssh -> CONTAINER_UNAVAILABLE
        sym_ws = self.root / 'forged-sym-ws'
        sym_ws.mkdir()
        (sym_ws / '.git').symlink_to(fake_ssh)
        with (
            mock.patch.dict(os.environ, {'PATH': str(self.bin_dir) + os.pathsep + os.environ.get('PATH', '')}),
            self.assertRaises(HubError) as ctx,
        ):
            adapter.run(
                {
                    'id': 'forged-sym',
                    'mode': 'read_only',
                    'workspace': str(sym_ws),
                    'prompt': 'inspect',
                    'deadline': time.time() + 30,
                    'log_dir': str(self.log_dir),
                },
                threading.Event(),
                lambda *_: None,
            )
        self.assertEqual(ctx.exception.code, 'CONTAINER_UNAVAILABLE')

        # 3. Real linked worktree without verified workspace_gitdir/workspace_commondir -> CONTAINER_UNAVAILABLE
        for mode in ('read_only', 'edit_worktree'):
            with (
                mock.patch.dict(os.environ, {'PATH': str(self.bin_dir) + os.pathsep + os.environ.get('PATH', '')}),
                self.assertRaises(HubError) as ctx,
            ):
                adapter.run(
                    {
                        'id': f'unverified-wt-{mode}',
                        'mode': mode,
                        'workspace': str(self.wt),
                        'prompt': 'inspect',
                        'deadline': time.time() + 30,
                        'log_dir': str(self.log_dir),
                    },
                    threading.Event(),
                    lambda *_: None,
                )
            self.assertEqual(ctx.exception.code, 'CONTAINER_UNAVAILABLE')

        # No docker run was ever invoked
        run_calls = [c for c in _read_calls(self.log_file) if c and c[0] == 'run']
        self.assertEqual(run_calls, [])

    def test_fail_closed_when_runtime_unavailable_never_falls_back_to_host(self):
        cfg = ContainerConfig(runtime='docker', image='agent-hub/codex:test')
        # Even if executable exists on host, container mode MUST fail closed, never run on host.
        host_marker = self.root / 'host-ran.txt'
        host_exe = self.root / 'host-cli'
        host_exe.write_text(f'#!/bin/sh\necho ran > {host_marker}\n', encoding='utf-8')
        host_exe.chmod(stat.S_IRWXU)
        adapter = _DummyCLI(str(host_exe), container_isolation=cfg)
        task = {
            'id': 'task-fail-1',
            'mode': 'read_only',
            'workspace': str(self.repo),
            'prompt': 'hi',
            'deadline': time.time() + 30,
            'log_dir': str(self.log_dir),
        }

        # 1. docker CLI missing on PATH
        with (
            mock.patch.dict(os.environ, {'PATH': str(self.root / 'empty-path')}),
            self.assertRaises(HubError) as ctx,
        ):
            adapter.run(task, threading.Event(), lambda *_: None)
        self.assertEqual(ctx.exception.code, 'CONTAINER_UNAVAILABLE')
        self.assertFalse(host_marker.exists())

        # 2. docker info fails
        clear_preflight_cache()
        _write_fake_docker(self.bin_dir, self.log_file, info_rc=1)
        with (
            mock.patch.dict(os.environ, {'PATH': str(self.bin_dir)}),
            self.assertRaises(HubError) as ctx,
        ):
            adapter.run(task, threading.Event(), lambda *_: None)
        self.assertEqual(ctx.exception.code, 'CONTAINER_UNAVAILABLE')
        self.assertFalse(host_marker.exists())

        # 3. docker info times out
        clear_preflight_cache()
        _write_fake_docker(self.bin_dir, self.log_file, info_sleep=2.0)
        with self.assertRaises(HubError) as ctx:
            check_container_runtime(cfg, timeout=0.1, use_cache=False, search_path=str(self.bin_dir))
        self.assertEqual(ctx.exception.code, 'CONTAINER_UNAVAILABLE')
        self.assertIn('超时', str(ctx.exception))

        # 4. docker image inspect fails (image not found)
        clear_preflight_cache()
        _write_fake_docker(self.bin_dir, self.log_file, info_rc=0, inspect_rc=1)
        with (
            mock.patch.dict(os.environ, {'PATH': str(self.bin_dir)}),
            self.assertRaises(HubError) as ctx,
        ):
            adapter.run(task, threading.Event(), lambda *_: None)
        self.assertEqual(ctx.exception.code, 'CONTAINER_UNAVAILABLE')
        self.assertFalse(host_marker.exists())

    def test_preflight_cache_reuses_result_and_respects_ttl(self):
        _write_fake_docker(self.bin_dir, self.log_file)
        cfg = ContainerConfig(runtime='docker', image='agent-hub/codex:test')
        check_container_runtime(cfg, cache_ttl=30.0, search_path=str(self.bin_dir))
        first_count = len(_read_calls(self.log_file))
        self.assertEqual(first_count, 2)  # info + image inspect

        # Second call within TTL hits cache (no new docker calls)
        check_container_runtime(cfg, cache_ttl=30.0, search_path=str(self.bin_dir))
        self.assertEqual(len(_read_calls(self.log_file)), 2)

        # Tiny TTL forces re-probe
        time.sleep(0.05)
        check_container_runtime(cfg, cache_ttl=0.01, search_path=str(self.bin_dir))
        self.assertEqual(len(_read_calls(self.log_file)), 4)

    def test_cancel_invokes_docker_kill_and_rm_f(self):
        _write_fake_docker(self.bin_dir, self.log_file, run_sleep=10.0)
        cfg = ContainerConfig(runtime='docker', image='agent-hub/codex:test')
        adapter = _DummyCLI('codex', container_isolation=cfg)
        task = {
            'id': 'task-cancel-7',
            'mode': 'read_only',
            'workspace': str(self.repo),
            'prompt': 'sleep',
            'deadline': time.time() + 30,
            'log_dir': str(self.log_dir),
        }
        cancel = threading.Event()
        timer = threading.Timer(0.2, cancel.set)
        timer.start()
        self.addCleanup(timer.cancel)

        with (
            mock.patch.dict(os.environ, {'PATH': str(self.bin_dir) + os.pathsep + os.environ.get('PATH', '')}),
            self.assertRaises(HubError) as ctx,
        ):
            adapter.run(task, cancel, lambda *_: None)

        self.assertEqual(ctx.exception.code, 'CANCELLED')
        calls = _read_calls(self.log_file)
        run_argv = next(c for c in calls if c and c[0] == 'run')
        cname = run_argv[run_argv.index('--name') + 1]
        self.assertIn(['kill', cname], calls)
        self.assertIn(['rm', '-f', cname], calls)
        self.assertLess(calls.index(['kill', cname]), calls.index(['rm', '-f', cname]))

    def test_timeout_invokes_docker_kill_and_rm_f(self):
        _write_fake_docker(self.bin_dir, self.log_file, run_sleep=10.0)
        cfg = ContainerConfig(runtime='docker', image='agent-hub/codex:test')
        adapter = _DummyCLI('codex', container_isolation=cfg)
        task = {
            'id': 'task-timeout-9',
            'mode': 'read_only',
            'workspace': str(self.repo),
            'prompt': 'sleep',
            'deadline': time.time() + 0.25,
            'log_dir': str(self.log_dir),
        }
        with (
            mock.patch.dict(os.environ, {'PATH': str(self.bin_dir) + os.pathsep + os.environ.get('PATH', '')}),
            self.assertRaises(HubError) as ctx,
        ):
            adapter.run(task, threading.Event(), lambda *_: None)

        self.assertEqual(ctx.exception.code, 'TIMED_OUT')
        calls = _read_calls(self.log_file)
        run_argv = next(c for c in calls if c and c[0] == 'run')
        cname = run_argv[run_argv.index('--name') + 1]
        self.assertIn(['kill', cname], calls)
        self.assertIn(['rm', '-f', cname], calls)

    def test_cleanup_kill_failure_retries_emits_error_and_marks_quarantine(self):
        _write_fake_docker(
            self.bin_dir,
            self.log_file,
            run_sleep=10.0,
            kill_rc=1,
            rm_rc=1,
            keep_container_on_rm=True,
        )
        cfg = ContainerConfig(runtime='docker', image='agent-hub/codex:test')
        adapter = _DummyCLI('codex', container_isolation=cfg)
        task = {
            'id': 'task-cleanup-fail-1',
            'mode': 'read_only',
            'workspace': str(self.repo),
            'prompt': 'sleep',
            'deadline': time.time() + 30,
            'log_dir': str(self.log_dir),
        }
        cancel = threading.Event()
        timer = threading.Timer(0.2, cancel.set)
        timer.start()
        self.addCleanup(timer.cancel)
        events = []

        with (
            mock.patch.dict(os.environ, {'PATH': str(self.bin_dir) + os.pathsep + os.environ.get('PATH', '')}),
            mock.patch('agent_hub.container.DEFAULT_CLEANUP_RETRY_DELAY', 0.01),
            self.assertRaises(HubError) as ctx,
        ):
            adapter.run(task, cancel, lambda k, d: events.append((k, d)))

        self.assertEqual(ctx.exception.code, 'CANCELLED')
        self.assertIs(ctx.exception.details.get('local_process_stopped'), False)
        self.assertIs(ctx.exception.details.get('container_cleanup_failed'), True)
        self.assertIs(ctx.exception.details.get('workspace_quarantined'), True)

        error_events = [d for k, d in events if k == 'error' and d.get('event') == 'container_cleanup_failed']
        self.assertEqual(len(error_events), 1)
        self.assertEqual(error_events[0]['attempts'], 3)
        self.assertTrue(error_events[0]['workspace_quarantined'])

        calls = _read_calls(self.log_file)
        run_argv = next(c for c in calls if c and c[0] == 'run')
        cname = run_argv[run_argv.index('--name') + 1]
        kill_calls = [c for c in calls if c == ['kill', cname]]
        inspect_calls = [c for c in calls if c and c[0] == 'inspect' and c[-1] == cname]
        self.assertEqual(len(kill_calls), 3)
        self.assertGreaterEqual(len(inspect_calls), 6)  # pre-check + post-check on each of 3 retries

    def test_cleanup_identity_mismatch_refuses_to_kill_wrong_container(self):
        _write_fake_docker(
            self.bin_dir,
            self.log_file,
            override_inspect_labels={'agent-hub.managed': 'true', 'agent-hub.task-id': 'other-task'},
        )
        cname = 'agent-hub-task-x-12345678'
        state_file = self.log_file.with_suffix('.state.json')
        state_file.write_text(json.dumps({cname: {'agent-hub.task-id': 'other-task'}}), encoding='utf-8')
        result = stop_container(
            str(self.bin_dir / 'docker'),
            cname,
            expected_labels=make_container_labels('task-x', cname),
            max_retries=3,
            retry_delay=0.0,
        )
        self.assertFalse(result['stopped'])
        self.assertTrue(result['identity_mismatch'])
        calls = _read_calls(self.log_file)
        self.assertFalse(any(c and c[0] in ('kill', 'rm') for c in calls))

    def test_antigravity_container_precedence_never_falls_back_to_seatbelt_or_host(self):
        # Even if container_isolation is attached after construction to an Antigravity
        # instance with os_sandbox='seatbelt' and Seatbelt available, container mode
        # must take precedence and fail closed when Docker is unavailable.
        host_marker = self.root / 'agy-host-ran.txt'
        host_exe = self.root / 'fake-agy'
        host_exe.write_text(f'#!/bin/sh\necho ran > {host_marker}\n', encoding='utf-8')
        host_exe.chmod(stat.S_IRWXU)

        agy = Antigravity(str(host_exe), os_sandbox='seatbelt')
        agy.container_isolation = ContainerConfig(runtime='docker', image='agy:test')
        with mock.patch('agent_hub.adapters.antigravity.seatbelt_available', return_value=True):
            self.assertFalse(agy.seatbelt_active())
            task = {
                'id': 'agy-container-1',
                'mode': 'edit_worktree',
                'workspace': str(self.wt),
                **self._wt_task_meta(),
                'prompt': 'hi',
                'deadline': time.time() + 30,
                'log_dir': str(self.log_dir),
            }
            with (
                mock.patch.dict(os.environ, {'PATH': str(self.root / 'empty-path')}),
                self.assertRaises(HubError) as ctx,
            ):
                agy.run(task, threading.Event(), lambda *_: None)
        self.assertEqual(ctx.exception.code, 'CONTAINER_UNAVAILABLE')
        self.assertFalse(host_marker.exists())


class ContainerDenylistAndConfigTests(unittest.TestCase):
    def setUp(self):
        clear_preflight_cache()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(clear_preflight_cache)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / 'home'
        self.home.mkdir()
        (self.home / '.codex').mkdir()
        (self.home / '.gemini' / 'antigravity-cli').mkdir(parents=True)
        (self.home / '.ssh').mkdir()
        (self.home / '.aws').mkdir()
        (self.home / '.config' / 'gh').mkdir(parents=True)

    def test_extra_ro_mounts_denylist_and_symlinks(self):
        denied_paths = [
            '/',
            str(self.home),
            str(self.home / '.ssh'),
            str(self.home / '.SSH'),  # case-insensitive bypass attempt
            str(self.home / '.ssh' / 'id_ed25519'),
            str(self.home / '.SSH' / 'id_ed25519'),
            str(self.home / '.aws'),
            str(self.home / '.Aws'),
            str(self.home / '.gnupg'),
            str(self.home / '.config' / 'gh'),
            str(self.home / '.Config' / 'GH'),
            str(self.home / '.config'),  # ancestor of .config/gh
            str(self.home / '.agent-hub'),
            '/etc/shadow',
            '/ETC/SHADOW',
            '/private/etc/shadow',
            '/etc',  # ancestor of /etc/shadow
            '/var/run/docker.sock',
            '/proc',
            '/sys',
            '/dev',
            '~/.codex',  # tilde shorthand not allowed
            'relative/path',
            '/tmp/bad,comma',
        ]
        if os.name != 'nt':
            sym_ssh = self.root / 'link-to-ssh'
            sym_ssh.symlink_to(self.home / '.ssh')
            denied_paths.append(str(sym_ssh))

            sym_home = self.root / 'link-to-home'
            sym_home.symlink_to(self.home)
            denied_paths.append(str(sym_home))

            secret_key = self.home / '.ssh' / 'id_ed25519'
            secret_key.write_text('PRIVATE', encoding='utf-8')
            hardlink_key = self.root / 'innocent-key-hardlink'
            os.link(secret_key, hardlink_key)
            denied_paths.append(str(hardlink_key))

        for bad in denied_paths:
            with self.subTest(bad=bad), self.assertRaises(HubError) as ctx:
                validate_extra_ro_mount(bad, home_dir=self.home)
            self.assertEqual(ctx.exception.code, 'INVALID_CONFIG')

        # Legitimate executor auth dirs are accepted and realpath-normalized
        for good in (str(self.home / '.codex'), str(self.home / '.gemini' / 'antigravity-cli')):
            canonical = validate_extra_ro_mount(good, home_dir=self.home)
            self.assertEqual(canonical, os.path.realpath(good))

    def test_config_parsing_host_default_and_validation(self):
        self.assertIsNone(parse_container_isolation({'kind': 'host'}, home_dir=self.home))

        parsed = parse_container_isolation(
            {
                'kind': 'container',
                'runtime': 'docker',
                'image': 'my-img:1.0',
                'network': 'bridge',
                'memory': '2g',
                'cpus': 1.5,
                'pids_limit': 128,
                'extra_ro_mounts': [str(self.home / '.codex')],
            },
            home_dir=self.home,
        )
        self.assertEqual(parsed.runtime, 'docker')
        self.assertEqual(parsed.image, 'my-img:1.0')
        self.assertEqual(parsed.network, 'bridge')
        self.assertEqual(parsed.memory, '2g')
        self.assertEqual(parsed.cpus, 1.5)
        self.assertEqual(parsed.pids_limit, 128)
        self.assertEqual(parsed.extra_ro_mounts, (os.path.realpath(str(self.home / '.codex')),))

        # Defaults when optional fields omitted
        minimal = parse_container_isolation({'kind': 'container', 'image': 'alpine:3.20'}, home_dir=self.home)
        self.assertEqual(minimal.runtime, 'docker')
        self.assertEqual(minimal.network, 'none')
        self.assertEqual(minimal.memory, '4g')
        self.assertEqual(minimal.cpus, 2)
        self.assertEqual(minimal.extra_ro_mounts, ())

        bad_configs = [
            {'kind': 'host', 'image': 'x'},
            {'kind': 'podman', 'image': 'x'},
            {'kind': 'container'},  # missing image
            {'kind': 'container', 'image': '-bad'},
            {'kind': 'container', 'image': 'x', 'runtime': 'podman'},
            {'kind': 'container', 'image': 'x', 'network': 'host'},
            {'kind': 'container', 'image': 'x', 'memory': '0g'},
            {'kind': 'container', 'image': 'x', 'cpus': 0},
            {'kind': 'container', 'image': 'x', 'cpus': True},
            {'kind': 'container', 'image': 'x', 'pids_limit': 1},
            {'kind': 'container', 'image': 'x', 'unknown_key': 1},
            {'kind': 'container', 'image': 'x', 'extra_ro_mounts': str(self.home / '.codex')},
        ]
        for bad in bad_configs:
            with self.subTest(bad=bad), self.assertRaises(HubError) as ctx:
                parse_container_isolation(bad, home_dir=self.home)
            self.assertEqual(ctx.exception.code, 'INVALID_CONFIG')

    def test_adapters_loader_host_and_container_and_non_cli_rejected(self):
        cfg_file = self.root / 'config.json'
        cfg_file.write_text(json.dumps({
            'agents': {
                'codex': {
                    'executable': 'codex',
                    'isolation': {'kind': 'container', 'runtime': 'docker', 'image': 'codex:test'},
                },
                'claude': {
                    'executable': 'claude',
                    'isolation': {'kind': 'host'},
                },
                'antigravity': {
                    'executable': 'agy',
                    'isolation': {'kind': 'container', 'image': 'agy:test', 'network': 'bridge'},
                },
            }
        }), encoding='utf-8')
        loaded = load_adapters(self.root)
        self.assertIsInstance(loaded['codex'].container_isolation, ContainerConfig)
        self.assertEqual(loaded['codex'].isolation, 'worktree')
        self.assertIsNone(loaded['claude'].container_isolation)
        self.assertEqual(loaded['claude'].isolation, 'worktree')
        self.assertIsInstance(loaded['antigravity'].container_isolation, ContainerConfig)
        self.assertEqual(loaded['antigravity'].os_sandbox, 'off')

        # Non-CLI executors (command / remote / muse) cannot use kind=container,
        # and explicit os_sandbox=seatbelt + isolation.kind=container is rejected.
        for bad_agent in (
            {'cmd_tool': {'kind': 'command', 'args': ['-c', 'print(1)'], 'modes': ['read_only'],
                          'isolation': {'kind': 'container', 'image': 'x'}}},
            {'muse': {'bridge_url': 'http://127.0.0.1:7898',
                      'isolation': {'kind': 'container', 'image': 'x'}}},
            {'antigravity': {'executable': 'agy', 'os_sandbox': 'seatbelt',
                             'isolation': {'kind': 'container', 'image': 'agy:test'}}},
        ):
            cfg_file.write_text(json.dumps({'agents': bad_agent}), encoding='utf-8')
            with self.subTest(bad_agent=bad_agent), self.assertRaises(HubError) as ctx:
                load_adapters(self.root)
            self.assertEqual(ctx.exception.code, 'INVALID_CONFIG')

        with self.assertRaises(HubError) as ctx:
            Antigravity('agy', os_sandbox='seatbelt',
                        container_isolation=ContainerConfig(runtime='docker', image='agy:test'))
        self.assertEqual(ctx.exception.code, 'INVALID_CONFIG')

    def test_permission_policy_and_diagnose_truthful_in_container_mode(self):
        cfg_none = ContainerConfig(runtime='docker', image='codex:test', network='none',
                                   extra_ro_mounts=(str(self.home / '.codex'),))
        codex = Codex('codex')
        codex.container_isolation = cfg_none
        edit_pol = codex.permission_policy('edit_worktree')
        ro_pol = codex.permission_policy('read_only')

        self.assertEqual(edit_pol['enforced_by'], 'container')
        self.assertTrue(edit_pol['enforced'])
        self.assertTrue(edit_pol['os_sandbox'])
        self.assertIs(edit_pol['network_isolated'], True)
        self.assertTrue(edit_pol['allows_write'])
        self.assertIn('network=none', edit_pol['scope_note'])
        self.assertIn('无法工作', edit_pol['scope_note'])
        self.assertIn(str(self.home / '.codex'), edit_pol['scope_note'])

        self.assertEqual(ro_pol['enforced_by'], 'container')
        self.assertIs(ro_pol['network_isolated'], True)
        self.assertFalse(ro_pol['allows_write'])
        self.assertIn('只读（ro）', ro_pol['scope_note'])

        # Claude preserves allows_commands=False; bridge network reports network_isolated=False
        claude = Claude('claude')
        claude.container_isolation = ContainerConfig(runtime='docker', image='claude:test', network='bridge')
        claude_pol = claude.permission_policy('edit_worktree')
        self.assertEqual(claude_pol['enforced_by'], 'container')
        self.assertFalse(claude_pol['allows_commands'])
        self.assertIs(claude_pol['network_isolated'], False)
        self.assertIn('network=bridge', claude_pol['scope_note'])

        # diagnose() reports CONTAINER_UNAVAILABLE when runtime missing
        with mock.patch.dict(os.environ, {'PATH': str(self.root / 'no-docker')}):
            diag = codex.diagnose()
        self.assertFalse(diag['available'])
        self.assertEqual(diag['isolation'], 'container')
        self.assertEqual(diag['container']['error_code'], 'CONTAINER_UNAVAILABLE')
        self.assertEqual(diag['permissions']['edit_worktree']['enforced_by'], 'container')

        # Host mode Codex permission_policy is unaffected
        host_codex = Codex('codex')
        self.assertEqual(host_codex.permission_policy('edit_worktree')['enforced_by'], 'codex_sandbox')


if __name__ == '__main__':
    unittest.main()
