import json
import os
import re
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from agent_hub.adapters.antigravity import Antigravity
from agent_hub.config import adapters, scheduler_options
from agent_hub.models import HubError
from agent_hub.processes import SpawnError
from agent_hub.seatbelt import SANDBOX_EXEC


class AntigravityTests(unittest.TestCase):
    def setUp(self):
        self.adapter = Antigravity('/usr/bin/true', env={'DISPLAY': ':0'})

    @contextmanager
    def _valid_agy_home(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / 'home'
            cli = home / '.gemini' / 'antigravity-cli'
            for name in ('brain', 'presence', 'log'):
                (cli / name).mkdir(parents=True)
            with mock.patch('agent_hub.adapters.antigravity.Path.home', return_value=home):
                yield home

    def _assert_run_blocked(self, home):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / 'wt'
            logs = Path(td) / 'logs'
            ws.mkdir()
            logs.mkdir()
            task = {
                'id': 'task-agy-state',
                'mode': 'edit_worktree',
                'workspace': str(ws),
                'prompt': 'hello',
                'deadline': time.time() + 30,
                'log_dir': str(logs),
            }
            with mock.patch('agent_hub.adapters.antigravity.Path.home', return_value=home), \
                    mock.patch('agent_hub.adapters.antigravity.seatbelt_available', return_value=True), \
                    mock.patch('agent_hub.adapters.base.executable_available', return_value=True), \
                    mock.patch('agent_hub.adapters.base.run_process') as run_proc:
                with self.assertRaises(HubError) as caught:
                    self.adapter.run(task, threading.Event(), lambda *_: None)
        self.assertEqual(caught.exception.code, 'SANDBOX_UNAVAILABLE')
        run_proc.assert_not_called()
        return str(caught.exception)

    def test_capabilities_mirror_codex_plus_delegate(self):
        self.assertEqual(self.adapter.capabilities,
                         ['read_only', 'edit_worktree', 'delegate'])

    @unittest.skipIf(os.name == 'nt', 'Seatbelt 仅在 macOS 上使用；POSIX 权限与路径断言不适用于 Windows')
    def test_read_only_wraps_with_seatbelt_when_available(self):
        with self._valid_agy_home() as home, \
                mock.patch('agent_hub.adapters.antigravity.seatbelt_available', return_value=True):
            argv = self.adapter.command({
                'id': 'task-ro-1',
                'prompt': 'summarize README',
                'mode': 'read_only',
                'workspace': '/tmp/ws',
            })
            policy = self.adapter.permission_policy('read_only')
        self._assert_agy_runtime_allows(argv[2], home)
        self.assertEqual(argv[0], SANDBOX_EXEC)
        self.assertEqual(argv[1], '-p')
        self.assertEqual(argv[3], '--')
        self.assertEqual(argv[4], '/usr/bin/true')
        self.assertIn('--dangerously-skip-permissions', argv[4:])
        self.assertNotIn('--mode', argv[4:])
        # read_only profile must not allow writing the workspace.
        self.assertNotIn('(subpath "/private/tmp/ws")', argv[2])
        self.assertNotIn('(subpath "/tmp/ws")', argv[2])
        self.assertTrue(policy['enforced'])
        self.assertFalse(policy['allows_write'])
        self.assertTrue(policy['os_sandbox'])
        self.assertEqual(policy['enforced_by'], 'antigravity_seatbelt_and_disposable_worktree')
        self.assertIn('已知限制', policy['scope_note'])
        self.assertIn('不信任执行器自述', policy['scope_note'])

    @unittest.skipIf(os.name == 'nt', 'Seatbelt 仅在 macOS 上使用；POSIX 权限与路径断言不适用于 Windows')
    def test_edit_worktree_wraps_with_seatbelt_when_available(self):
        with self._valid_agy_home() as home, \
                mock.patch('agent_hub.adapters.antigravity.seatbelt_available', return_value=True):
            argv = self.adapter.command({
                'id': 'task-edit-1',
                'prompt': 'fix bug',
                'mode': 'edit_worktree',
                'workspace': '/tmp/wt',
                'workspace_gitdir': '/tmp/repo/.git/worktrees/wt',
                'workspace_commondir': '/tmp/repo/.git',
                'workspace_branch': 'hub/task-edit-1',
            })
            policy = self.adapter.permission_policy('edit_worktree')
        self.assertEqual(argv[0], SANDBOX_EXEC)
        self.assertEqual(argv[3], '--')
        self.assertIn('--dangerously-skip-permissions', argv[4:])
        self.assertIn('(deny file-write* (subpath "/"))', argv[2])
        self.assertIn('hub/task-edit-1', argv[2])
        self._assert_agy_runtime_allows(argv[2], home)
        self.assertTrue(policy['enforced'])
        self.assertTrue(policy['allows_write'])
        self.assertTrue(policy['os_sandbox'])
        self.assertEqual(policy['workspace'], 'git_worktree')
        self.assertEqual(policy['enforced_by'], 'antigravity_seatbelt_and_worktree')
        self.assertIn('已知限制', policy['scope_note'])
        self.assertIn('不信任执行器自述', policy['scope_note'])

    def _assert_agy_runtime_allows(self, profile, home):
        root = os.path.normpath(os.path.abspath(str(Path(home) / '.gemini' / 'antigravity-cli')))
        for sub in ('brain', 'presence', 'log'):
            self.assertIn(f'(subpath "{root}/{sub}")', profile)
        for name in (
            'jetbox_summaries_proto.pb',
            'jetbox_summaries_proto.pb-journal',
            'jetbox_summaries_proto.pb-wal',
            'jetbox_summaries_proto.pb-shm',
        ):
            self.assertIn(f'(literal "{root}/{name}")', profile)
        pattern = '^' + re.escape(root) + r'/jetbox_summaries_proto\.pb\.[^/]+\.tmp$'
        self.assertIn(f'(regex #"{pattern}")', profile)
        self.assertNotIn(f'(subpath "{root}")', profile)
        real = os.path.realpath(root)
        if real != root:
            self.assertNotIn(real, profile)
        self.assertNotIn('settings.json', profile)
        self.assertNotIn(f'{root}/bin', profile)
        self.assertNotIn('conversation_summaries', profile)
        self.assertNotIn('bin/agentapi', profile)

    @unittest.skipIf(os.name == 'nt', 'Seatbelt 仅在 macOS 上使用；POSIX 权限与路径断言不适用于 Windows')
    def test_agy_runtime_allows_use_lexical_paths_not_symlink_targets(self):
        with self._valid_agy_home() as home, \
                mock.patch('agent_hub.adapters.antigravity.seatbelt_available', return_value=True):
            profiles = [
                self.adapter.command({
                    'id': 'task-agy-paths',
                    'prompt': 'check',
                    'mode': mode,
                    'workspace': '/tmp/agy-ws',
                    'workspace_gitdir': '/tmp/agy-repo/.git/worktrees/agy-ws',
                    'workspace_commondir': '/tmp/agy-repo/.git',
                    'workspace_branch': 'hub/task-agy-paths',
                })[2]
                for mode in ('read_only', 'edit_worktree')
            ]
        for profile in profiles:
            self._assert_agy_runtime_allows(profile, home)
            self.assertNotIn('settings.json', profile)
            self.assertNotIn('bin/agentapi', profile)
            self.assertNotIn('other-file.txt', profile)
            root = os.path.normpath(os.path.abspath(str(Path(home) / '.gemini' / 'antigravity-cli')))
            deny_at = profile.index('(deny file-write* (subpath "/"))')
            allow_at = profile.index(f'(subpath "{root}/brain")')
            self.assertLess(deny_at, allow_at)

    @unittest.skipIf(os.name == 'nt', 'Seatbelt 仅在 macOS 上使用；POSIX 权限与路径断言不适用于 Windows')
    def test_agy_state_dir_symlink_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            home = base / 'home'
            cli = home / '.gemini' / 'antigravity-cli'
            (cli / 'presence').mkdir(parents=True)
            (cli / 'log').mkdir()
            outside = base / 'outside-brain'
            outside.mkdir()
            (cli / 'brain').symlink_to(outside)
            self.assertIn('symlink', self._assert_run_blocked(home))

    @unittest.skipIf(os.name == 'nt', 'Seatbelt 仅在 macOS 上使用；POSIX 权限与路径断言不适用于 Windows')
    def test_agy_summary_symlink_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            home = base / 'home'
            cli = home / '.gemini' / 'antigravity-cli'
            for name in ('brain', 'presence', 'log'):
                (cli / name).mkdir(parents=True)
            secret = base / 'secret'
            secret.write_text('x', encoding='utf-8')
            (cli / 'jetbox_summaries_proto.pb').symlink_to(secret)
            self.assertIn('symlink', self._assert_run_blocked(home))

    @unittest.skipIf(os.name == 'nt', 'Seatbelt 仅在 macOS 上使用；POSIX 权限与路径断言不适用于 Windows')
    def test_agy_summary_hardlink_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            home = base / 'home'
            cli = home / '.gemini' / 'antigravity-cli'
            for name in ('brain', 'presence', 'log'):
                (cli / name).mkdir(parents=True)
            secret = base / 'secret'
            secret.write_text('x', encoding='utf-8')
            os.link(secret, cli / 'jetbox_summaries_proto.pb')
            self.assertIn('hard link', self._assert_run_blocked(home))

    @unittest.skipIf(os.name == 'nt', 'Seatbelt 仅在 macOS 上使用；POSIX 权限与路径断言不适用于 Windows')
    def test_agy_state_realpath_escape_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            home = base / 'home'
            outside = base / 'outside'
            home.mkdir()
            for name in ('brain', 'presence', 'log'):
                (outside / 'antigravity-cli' / name).mkdir(parents=True)
            (home / '.gemini').symlink_to(outside)
            self.assertIn('realpath', self._assert_run_blocked(home))

    @unittest.skipIf(os.name == 'nt', 'Seatbelt 仅在 macOS 上使用；POSIX 权限与路径断言不适用于 Windows')
    def test_preexisting_hardlink_inside_brain_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            home = base / 'home'
            cli = home / '.gemini' / 'antigravity-cli'
            for name in ('brain', 'presence', 'log'):
                (cli / name).mkdir(parents=True)
            secret = base / 'secret'
            secret.write_text('x', encoding='utf-8')
            os.link(secret, cli / 'brain' / 'linked')
            self.assertIn('hard link', self._assert_run_blocked(home))

    def test_os_sandbox_off_disables_seatbelt_wrapping(self):
        off_adapter = Antigravity('/usr/bin/true', env={'DISPLAY': ':0'}, os_sandbox='off')
        with mock.patch('agent_hub.adapters.antigravity.seatbelt_available', return_value=True):
            argv_ro = off_adapter.command({
                'prompt': 'read', 'mode': 'read_only', 'workspace': '/tmp/ws',
            })
            argv_edit = off_adapter.command({
                'prompt': 'edit', 'mode': 'edit_worktree', 'workspace': '/tmp/wt',
            })
            policy_ro = off_adapter.permission_policy('read_only')
            policy_edit = off_adapter.permission_policy('edit_worktree')
        self.assertEqual(argv_ro[0], '/usr/bin/true')
        self.assertEqual(argv_edit[0], '/usr/bin/true')
        self.assertFalse(policy_ro['enforced'])
        self.assertFalse(policy_edit['enforced'])
        self.assertFalse(policy_ro['os_sandbox'])
        self.assertFalse(policy_edit['os_sandbox'])
        self.assertIs(policy_ro['network_isolated'], False)
        self.assertIs(policy_edit['network_isolated'], False)
        self.assertIn('os_sandbox=off', policy_ro['scope_note'])
        self.assertIn('absolute paths', policy_ro['scope_note'])
        self.assertIn('os_sandbox=off', policy_edit['scope_note'])
        self.assertIn('absolute paths', policy_edit['scope_note'])

    def test_non_macos_fallback_disables_seatbelt_and_reports_in_policy(self):
        with mock.patch('agent_hub.adapters.antigravity.seatbelt_available', return_value=False), \
                mock.patch('agent_hub.adapters.antigravity.seatbelt_unavailable_reason',
                           return_value='non-macOS platform (linux)'):
            argv = self.adapter.command({
                'prompt': 'fix bug', 'mode': 'edit_worktree', 'workspace': '/tmp/wt',
            })
            policy_ro = self.adapter.permission_policy('read_only')
            policy_edit = self.adapter.permission_policy('edit_worktree')
        self.assertEqual(argv[0], '/usr/bin/true')
        self.assertFalse(policy_ro['enforced'])
        self.assertFalse(policy_edit['enforced'])
        self.assertFalse(policy_ro['os_sandbox'])
        self.assertFalse(policy_edit['os_sandbox'])
        self.assertIs(policy_ro['network_isolated'], False)
        self.assertIs(policy_edit['network_isolated'], False)
        self.assertEqual(policy_ro['enforced_by'], 'antigravity_disposable_worktree_without_os_sandbox')
        self.assertIn('non-macOS platform (linux)', policy_ro['scope_note'])
        self.assertIn('absolute paths', policy_ro['scope_note'])
        self.assertIn('non-macOS platform (linux)', policy_edit['scope_note'])
        self.assertIn('absolute paths', policy_edit['scope_note'])

    def test_invalid_os_sandbox_is_rejected(self):
        for bad in ('invalid', '', 123, True):
            with self.subTest(bad=bad), self.assertRaises(HubError) as caught:
                Antigravity('agy', os_sandbox=bad)
            self.assertEqual(caught.exception.code, 'INVALID_CONFIG')

    def test_delegate_is_plain_print_and_never_wrapped(self):
        with mock.patch('agent_hub.adapters.antigravity.seatbelt_available', return_value=True):
            argv = self.adapter.command({
                'prompt': 'hi', 'mode': 'delegate', 'workspace': '/tmp/ws',
            })
            policy = self.adapter.permission_policy('delegate')
        self.assertEqual(argv[0], '/usr/bin/true')
        self.assertNotIn('--dangerously-skip-permissions', argv)
        self.assertNotIn('--sandbox', argv)
        self.assertNotIn('--model', argv)
        self.assertFalse(policy['enforced'])
        self.assertFalse(policy['os_sandbox'])
        self.assertIs(policy['network_isolated'], False)
        with mock.patch('agent_hub.adapters.antigravity.seatbelt_available', return_value=True):
            self.assertIs(self.adapter.permission_policy('read_only')['network_isolated'], False)
            self.assertIs(self.adapter.permission_policy('edit_worktree')['network_isolated'], False)

    @unittest.skipIf(os.name == 'nt', 'Seatbelt 仅在 macOS 上使用；POSIX 权限与路径断言不适用于 Windows')
    def test_run_sets_per_task_tmpdir_in_env_and_profile(self):
        captured = {}

        def fake_run_process(argv, cwd, env, cancel, deadline, log_dir, observed, allow_hub_events=False):
            captured['argv'] = argv
            captured['env'] = dict(env)
            captured['tmpdir_existed_during_run'] = Path(env['TMPDIR']).is_dir()
            return 0, 'ok\n', '', {'stdout': 'out', 'stderr': 'err'}

        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / 'wt'
            logs = Path(td) / 'logs'
            ws.mkdir()
            logs.mkdir()
            task = {
                'id': 'task-tmpdir-check',
                'mode': 'edit_worktree',
                'workspace': str(ws),
                'prompt': 'hello',
                'deadline': time.time() + 30,
                'log_dir': str(logs),
            }
            with self._valid_agy_home(), \
                    mock.patch('agent_hub.adapters.antigravity.seatbelt_available', return_value=True), \
                    mock.patch('agent_hub.adapters.base.executable_available', return_value=True), \
                    mock.patch('agent_hub.adapters.base.run_process', side_effect=fake_run_process):
                result = self.adapter.run(task, threading.Event(), lambda *_: None)

        self.assertEqual(result['answer'], 'ok')
        self.assertEqual(captured['argv'][0], SANDBOX_EXEC)
        tmpdir = captured['env']['TMPDIR']
        self.assertIn('agent-hub-antigravity', tmpdir)
        self.assertTrue(captured['tmpdir_existed_during_run'])
        self.assertIn(f'(subpath "{tmpdir}")', captured['argv'][2])
        # Per-task tmpdir is cleaned up after run completes.
        self.assertFalse(Path(tmpdir).exists())

    def test_seatbelt_profile_generation_failure_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / 'wt'
            logs = Path(td) / 'logs'
            ws.mkdir()
            logs.mkdir()
            task = {
                'id': 'task-bad-branch',
                'mode': 'edit_worktree',
                'workspace': str(ws),
                'workspace_gitdir': str(Path(td) / 'common' / 'worktrees' / 'wt'),
                'workspace_commondir': str(Path(td) / 'common'),
                'workspace_branch': '../escape',
                'prompt': 'hello',
                'deadline': time.time() + 30,
                'log_dir': str(logs),
            }
            with self._valid_agy_home(), \
                    mock.patch('agent_hub.adapters.antigravity.seatbelt_available', return_value=True), \
                    mock.patch('agent_hub.adapters.base.executable_available', return_value=True), \
                    mock.patch('agent_hub.adapters.base.run_process') as run_proc:
                with self.assertRaises(HubError) as caught:
                    self.adapter.run(task, threading.Event(), lambda *_: None)
            self.assertEqual(caught.exception.code, 'SANDBOX_UNAVAILABLE')
            run_proc.assert_not_called()

    def test_seatbelt_sandbox_exec_spawn_failure_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / 'wt'
            logs = Path(td) / 'logs'
            ws.mkdir()
            logs.mkdir()
            task = {
                'id': 'task-spawn-fail',
                'mode': 'edit_worktree',
                'workspace': str(ws),
                'prompt': 'hello',
                'deadline': time.time() + 30,
                'log_dir': str(logs),
            }
            with self._valid_agy_home(), \
                    mock.patch('agent_hub.adapters.antigravity.seatbelt_available', return_value=True), \
                    mock.patch('agent_hub.adapters.base.executable_available', return_value=True), \
                    mock.patch('agent_hub.adapters.base.run_process',
                               side_effect=SpawnError(OSError('sandbox-exec failed'))):
                with self.assertRaises(HubError) as caught:
                    self.adapter.run(task, threading.Event(), lambda *_: None)
            self.assertEqual(caught.exception.code, 'SANDBOX_UNAVAILABLE')

    def test_seatbelt_sandbox_exec_profile_error_fails_closed(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Path(td) / 'wt'
            logs = Path(td) / 'logs'
            ws.mkdir()
            logs.mkdir()
            task = {
                'id': 'task-sb-exit',
                'mode': 'edit_worktree',
                'workspace': str(ws),
                'prompt': 'hello',
                'deadline': time.time() + 30,
                'log_dir': str(logs),
            }
            with self._valid_agy_home(), \
                    mock.patch('agent_hub.adapters.antigravity.seatbelt_available', return_value=True), \
                    mock.patch('agent_hub.adapters.base.executable_available', return_value=True), \
                    mock.patch('agent_hub.adapters.base.run_process',
                               return_value=(65, '', 'sandbox-exec: syntax error', {'stdout': 'o', 'stderr': 'e'})):
                with self.assertRaises(HubError) as caught:
                    self.adapter.run(task, threading.Event(), lambda *_: None)
            self.assertEqual(caught.exception.code, 'SANDBOX_UNAVAILABLE')

    def test_example_config_routes_each_antigravity_model(self):
        example = Path(__file__).resolve().parents[1] / 'config.example.json'
        task = {'prompt': 'hi', 'mode': 'delegate', 'workspace': '/tmp/ws'}
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / 'config.json').write_text(example.read_text(encoding='utf-8'), encoding='utf-8')
            configured = adapters(td)
            limits = scheduler_options(td)['per_agent_concurrency']

        self.assertIn('codex_sol', configured)
        self.assertIn('codex_sol', limits)
        for name, model in [('antigravity', 'gemini-4-neon-medium'),
                            ('antigravity_hydrogen', 'gemini-4-hydrogen-medium'),
                            ('antigravity_claude', 'claude-opus-5-5-medium')]:
            with self.subTest(name=name):
                self.assertIsInstance(configured[name], Antigravity)
                self.assertEqual(configured[name].command(task)[1:3], ['--model', model])
                self.assertIn(name, limits)

    def test_legacy_config_keeps_model_in_args(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / 'config.json').write_text(json.dumps({'agents': {
                'antigravity': {'executable': 'agy', 'args': ['--model', 'legacy-model']},
            }}), encoding='utf-8')
            configured = adapters(td)

        task = {'prompt': 'hi', 'mode': 'delegate', 'workspace': '/tmp/ws'}
        self.assertEqual(configured['antigravity'].command(task)[1:4],
                         ['--model', 'legacy-model', '-p'])

    def test_config_os_sandbox_is_passed_through(self):
        for value, expected in [(None, 'seatbelt'), ('off', 'off'), ('seatbelt', 'seatbelt')]:
            with self.subTest(value=value), tempfile.TemporaryDirectory() as td:
                item = {'executable': 'agy'}
                if value is not None:
                    item['os_sandbox'] = value
                (Path(td) / 'config.json').write_text(json.dumps({'agents': {'antigravity': item}}),
                                                      encoding='utf-8')
                self.assertEqual(adapters(td)['antigravity'].os_sandbox, expected)
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / 'config.json').write_text(json.dumps({'agents': {'antigravity': {
                'executable': 'agy', 'os_sandbox': 'bogus'}}}), encoding='utf-8')
            with self.assertRaises(HubError) as caught:
                adapters(td)
            self.assertEqual(caught.exception.code, 'INVALID_CONFIG')

    def test_invalid_model_is_rejected(self):
        for model in ('  ', 123):
            with self.subTest(model=model), self.assertRaises(HubError) as caught:
                Antigravity('agy', model=model)
            self.assertEqual(caught.exception.code, 'INVALID_CONFIG')

    def test_unsupported_mode_rejected(self):
        with self.assertRaises(HubError) as caught:
            self.adapter.command({'prompt': 'x', 'mode': 'text_only', 'workspace': '/tmp'})
        self.assertEqual(caught.exception.code, 'UNSUPPORTED_MODE')

    def test_parse_rejects_empty(self):
        with self.assertRaises(HubError) as caught:
            self.adapter.parse('   \n')
        self.assertEqual(caught.exception.code, 'INVALID_OUTPUT')
        self.assertEqual(self.adapter.parse('hello\n')['answer'], 'hello')

    def test_readonly_prepare_uses_git_worktree_when_available(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / 'README.md').write_text('hi\n', encoding='utf-8')
            import subprocess
            subprocess.check_call(['git', 'init', '-q'], cwd=td)
            subprocess.check_call(['git', 'add', 'README.md'], cwd=td)
            subprocess.check_call(
                ['git', '-c', 'user.email=t@t', '-c', 'user.name=t', 'commit', '-qm', 'i'], cwd=td)
            ws, cleanup = self.adapter._prepare_readonly_workspace(td)
            try:
                self.assertTrue(Path(ws).joinpath('README.md').is_file())
                self.assertNotEqual(Path(ws).resolve(), root.resolve())
            finally:
                cleanup()
            self.assertFalse(Path(ws).exists())


if __name__ == '__main__':
    unittest.main()
