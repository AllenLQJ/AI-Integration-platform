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

from agent_hub.adapters.base import CLI
from agent_hub.adapters.claude import Claude
from agent_hub.adapters.codex import Codex
from agent_hub.config import adapters as load_adapters
from agent_hub.container import (
    ContainerConfig,
    check_container_runtime,
    clear_preflight_cache,
    parse_container_isolation,
    validate_extra_ro_mount,
)
from agent_hub.models import HubError


def _write_fake_docker(bin_dir, log_file, *, info_rc=0, inspect_rc=0, info_sleep=0.0, run_sleep=0.0, run_rc=0, run_stdout='{"ok": true}\n'):
    """Create a fake `docker` executable that records all argv calls to log_file."""
    script = Path(bin_dir) / 'docker'
    code = f"""#!{sys.executable}
import json, sys, time
from pathlib import Path

log_file = Path({str(log_file)!r})
args = sys.argv[1:]
with log_file.open('a', encoding='utf-8') as f:
    f.write(json.dumps(args, ensure_ascii=False) + '\\n')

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

if cmd == 'run':
    if {run_sleep!r} > 0:
        time.sleep({run_sleep!r})
    sys.stdout.write({run_stdout!r})
    sys.stdout.flush()
    sys.exit({run_rc!r})

if cmd in ('kill', 'rm'):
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

    def _run_args_env_dict(self, argv):
        env_map = {}
        i = 0
        while i < len(argv):
            if argv[i] == '-e' and i + 1 < len(argv):
                k, _, v = argv[i + 1].partition('=')
                env_map[k] = v
                i += 2
            else:
                i += 1
        return env_map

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

    def test_edit_worktree_docker_run_flags_mounts_and_stripped_env(self):
        _write_fake_docker(self.bin_dir, self.log_file)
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
            env={'SAFE_FLAG': 'yes', 'OPENAI_API_KEY': 'sk-secret-extra', 'MY_CUSTOM_TOKEN': 'tok-123'},
            env_passthrough=['MY_CUSTOM_TOKEN'],
            container_isolation=cfg,
        )
        task = {
            'id': 'task-edit-42',
            'mode': 'edit_worktree',
            'workspace': str(self.wt),
            'workspace_branch': 'hub/task-1',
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

        # Container name contains task ID
        cname = argv[argv.index('--name') + 1]
        self.assertTrue(cname.startswith('agent-hub-task-edit-42-'))

        # Mounts: workspace rw, git commondir & gitdir rw, extra_ro_mounts ro, home NOT mounted
        ws_real = os.path.realpath(str(self.wt))
        common_real = os.path.realpath(str(self.repo / '.git'))
        wt_gitdir_real = os.path.realpath(str(self.repo / '.git' / 'worktrees' / 'wt-1'))
        auth_real = os.path.realpath(str(self.auth_dir))
        self.assertEqual(argv[argv.index('-w') + 1], ws_real)

        mounts = self._run_args_mounts(argv)
        self.assertIn(f'type=bind,source={ws_real},target={ws_real}', mounts)
        self.assertIn(f'type=bind,source={common_real},target={common_real}', mounts)
        self.assertIn(f'type=bind,source={wt_gitdir_real},target={wt_gitdir_real}', mounts)
        self.assertIn(f'type=bind,source={auth_real},target={auth_real},readonly', mounts)
        home_real = os.path.realpath(str(Path.home()))
        self.assertFalse(any(f'source={home_real},' in m for m in mounts))

        # Environment: credential vars stripped, passthrough & safe vars kept
        env_map = self._run_args_env_dict(argv)
        self.assertEqual(env_map.get('SAFE_FLAG'), 'yes')
        self.assertEqual(env_map.get('MY_CUSTOM_TOKEN'), 'tok-123')
        self.assertEqual(env_map.get('TMPDIR'), '/tmp')
        for secret_key in ('AWS_SECRET_ACCESS_KEY', 'GITHUB_TOKEN', 'SSH_AUTH_SOCK', 'OPENAI_API_KEY'):
            self.assertNotIn(secret_key, env_map)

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
            str(self.home / '.ssh' / 'id_ed25519'),
            str(self.home / '.aws'),
            str(self.home / '.gnupg'),
            str(self.home / '.config' / 'gh'),
            str(self.home / '.config'),  # ancestor of .config/gh
            str(self.home / '.agent-hub'),
            '/etc/shadow',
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

        # Non-CLI executors (command / remote / muse) cannot use kind=container
        for bad_agent in (
            {'cmd_tool': {'kind': 'command', 'args': ['-c', 'print(1)'], 'modes': ['read_only'],
                          'isolation': {'kind': 'container', 'image': 'x'}}},
            {'muse': {'bridge_url': 'http://127.0.0.1:7898',
                      'isolation': {'kind': 'container', 'image': 'x'}}},
        ):
            cfg_file.write_text(json.dumps({'agents': bad_agent}), encoding='utf-8')
            with self.subTest(bad_agent=bad_agent), self.assertRaises(HubError) as ctx:
                load_adapters(self.root)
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
        self.assertTrue(edit_pol['allows_write'])
        self.assertIn('network=none', edit_pol['scope_note'])
        self.assertIn('无法工作', edit_pol['scope_note'])
        self.assertIn(str(self.home / '.codex'), edit_pol['scope_note'])

        self.assertEqual(ro_pol['enforced_by'], 'container')
        self.assertFalse(ro_pol['allows_write'])
        self.assertIn('只读（ro）', ro_pol['scope_note'])

        # Claude preserves allows_commands=False
        claude = Claude('claude')
        claude.container_isolation = ContainerConfig(runtime='docker', image='claude:test', network='bridge')
        claude_pol = claude.permission_policy('edit_worktree')
        self.assertEqual(claude_pol['enforced_by'], 'container')
        self.assertFalse(claude_pol['allows_commands'])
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
