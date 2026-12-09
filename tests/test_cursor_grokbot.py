"""验证回复关联、单次发送、崩溃隔离和 Cursor 配置边界，不消耗模型额度。"""
import io
import itertools
import hashlib
import json
import subprocess
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch
from agent_hub.adapters.grok_build import GrokBuild
from agent_hub.adapters.grokbot import GrokBot
from agent_hub.models import HubError
from agent_hub.config import adapters
from agent_hub.__main__ import main


class GrokBuildTests(unittest.TestCase):
    def test_legacy_cli_config_loads_under_new_name_and_ide_is_ignored(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td, 'config.json')
            legacy = {'cursor': {'kind': 'ide', 'executable': 'unused-ide'},
                      'cursor_cli': {'executable': 'legacy-cli'}}
            path.write_text(json.dumps({'agents': legacy}))
            configured = adapters(td)
            self.assertEqual(set(configured), {'grok_build'})
            self.assertEqual(configured['grok_build'].executable, 'legacy-cli')
            legacy['grok_build'] = {'executable': 'new-cli'}
            path.write_text(json.dumps({'agents': legacy}))
            self.assertEqual(adapters(td)['grok_build'].executable, 'new-cli')

    def test_named_grok_build_instance(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td, 'config.json')
            credentials = Path(td, 'credentials.json')
            credentials.write_text(json.dumps({'backendUrl': 'https://api2.cursor.sh', 'apiKey': 'named-key'}))
            credentials.chmod(0o600)
            path.write_text(json.dumps({'agents': {
                'grok_build': {'executable': 'cursor-agent', 'args': ['--model', 'grok-4.7-medium'],
                               'sandbox': 'disabled'},
                'cursor_claude': {'kind': 'grok_build', 'executable': 'cursor-agent',
                                  'args': ['--model', 'claude-opus-5-5-medium'], 'sandbox': 'enabled',
                                  'credentials_file': str(credentials),
                                  'env': {'CURSOR_API_KEY': 'named'}},
            }}))
            loaded = adapters(td)
            self.assertEqual(set(loaded), {'grok_build', 'cursor_claude'})
            self.assertIsInstance(loaded['cursor_claude'], GrokBuild)
            self.assertIsInstance(loaded['grok_build'], GrokBuild)
            self.assertEqual(loaded['grok_build'].name, 'grok_build')
            self.assertEqual(loaded['cursor_claude'].name, 'cursor_claude')
            self.assertEqual(loaded['cursor_claude'].credentials_file, str(credentials))
            self.assertIsNot(loaded['cursor_claude'], loaded['grok_build'])
            self.assertEqual(loaded['cursor_claude'].args, ['--model', 'claude-opus-5-5-medium'])
            self.assertEqual(loaded['cursor_claude'].sandbox, 'enabled')
            self.assertEqual(loaded['cursor_claude'].env, {'CURSOR_API_KEY': 'named'})
            command = loaded['cursor_claude'].command(dict(workspace=td, mode='read_only', prompt='hi'))
            self.assertEqual(command[1:3], ['--model', 'claude-opus-5-5-medium'])
            self.assertIn('enabled', command)
            self.assertEqual(loaded['grok_build'].args, ['--model', 'grok-4.7-medium'])
            self.assertEqual(loaded['grok_build'].sandbox, 'disabled')

            path.write_text(json.dumps({'agents': {
                'cursor_cli': {'executable': 'legacy-cli'},
                'cursor_claude': {'kind': 'grok_build', 'executable': 'cursor-agent',
                                  'args': ['--model', 'claude-opus-5-5-medium'], 'sandbox': 'enabled'},
            }}))
            migrated = adapters(td)
            self.assertEqual(set(migrated), {'grok_build', 'cursor_claude'})
            self.assertEqual(migrated['grok_build'].executable, 'legacy-cli')
            self.assertEqual(migrated['cursor_claude'].sandbox, 'enabled')

            for bad in (
                {'Cursor_Claude': {'kind': 'grok_build', 'executable': 'cursor-agent'}},
                {'cursor': {'kind': 'grok_build', 'executable': 'cursor-agent'}},
                {'cursor_claude': {'kind': 'grok_build'}},
                {'cursor_claude': {'kind': 'grok_build', 'executable': '  '}},
                {'cursor_claude': {'kind': 'other', 'executable': 'cursor-agent'}},
                {'cursor_claude': {'executable': 'cursor-agent'}},
            ):
                path.write_text(json.dumps({'agents': bad}))
                with self.subTest(bad=bad), self.assertRaises(HubError) as caught:
                    adapters(td)
                self.assertEqual(caught.exception.code, 'INVALID_CONFIG')

            example = Path(__file__).resolve().parents[1] / 'config.example.json'
            example_agents = json.loads(example.read_text(encoding='utf-8'))['agents']
            self.assertEqual(example_agents['cursor_claude']['kind'], 'grok_build')
            self.assertFalse(example_agents['cursor_claude']['enabled'])
            self.assertEqual(example_agents['cursor_claude']['args'], ['--model', 'claude-opus-5-5-medium'])
            path.write_text(example.read_text(encoding='utf-8'), encoding='utf-8')
            self.assertNotIn('cursor_claude', adapters(td))
            enabled = json.loads(example.read_text(encoding='utf-8'))
            enabled['agents']['cursor_claude']['enabled'] = True
            path.write_text(json.dumps(enabled), encoding='utf-8')
            sample = adapters(td)['cursor_claude']
            self.assertIsInstance(sample, GrokBuild)
            self.assertEqual(sample.args, ['--model', 'claude-opus-5-5-medium'])
            self.assertEqual(sample.sandbox, 'enabled')

    def test_named_instance_credentials_file_reaches_cursor_api_key(self):
        with tempfile.TemporaryDirectory() as td:
            credentials = Path(td, 'credentials.json')
            credentials.write_text(json.dumps({'backendUrl': 'https://api2.cursor.sh', 'apiKey': 'named-key'}))
            credentials.chmod(0o600)
            Path(td, 'config.json').write_text(json.dumps({'agents': {
                'cursor_claude': {'kind': 'grok_build', 'executable': 'cursor-agent',
                                  'credentials_file': str(credentials)},
            }}))
            cursor = adapters(td)['cursor_claude']
            self.assertEqual(cursor.credentials_file, str(credentials))
            self.assertEqual(cursor.name, 'cursor_claude')
            task = dict(workspace=td, log_dir=str(Path(td)/'data/logs/named-auth'), mode='read_only', prompt='hi')
            with patch('agent_hub.adapters.grok_build.CLI.run', return_value={}) as run:
                cursor.run(task, threading.Event(), lambda *args: None)
            self.assertEqual(run.call_args.args[0].env['CURSOR_API_KEY'], 'named-key')

    def test_instance_name_isolates_config_dir_and_tmpdir_without_changing_grok_build_key(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            workspace = (root / 'workspace').resolve()
            workspace.mkdir()
            mode = 'edit_worktree'
            task = dict(workspace=str(workspace), log_dir=str(root / 'data/logs/task-iso'),
                        mode=mode, prompt='run')
            # 改动前：sha256(mode + NUL + resolved workspace)，不含执行器名。
            legacy = hashlib.sha256((mode + '\0' + str(workspace)).encode()).hexdigest()
            named_key = hashlib.sha256(
                ('cursor_claude' + '\0' + mode + '\0' + str(workspace)).encode()).hexdigest()
            canonical = GrokBuild('unused', sandbox='enabled')
            named = GrokBuild('unused', sandbox='enabled', name='cursor_claude')
            user_temp = root / 'user-temp'
            with patch.object(GrokBuild, '_worktree_config_enabled', return_value=False), \
                 patch.object(GrokBuild, '_user_temp_dir', return_value=str(user_temp)), \
                 patch('agent_hub.adapters.grok_build.CLI.run', return_value={}) as run:
                canonical.run(task, threading.Event(), lambda *args: None)
                canon_env = run.call_args.args[0].env
                named.run(dict(task, log_dir=str(root / 'data/logs/task-iso-named')),
                          threading.Event(), lambda *args: None)
                named_env = run.call_args.args[0].env
            self.assertEqual(Path(canon_env['CURSOR_CONFIG_DIR']).name, legacy)
            self.assertEqual(Path(canon_env['TMPDIR']).name, legacy)
            self.assertEqual(Path(named_env['CURSOR_CONFIG_DIR']).name, named_key)
            self.assertEqual(Path(named_env['TMPDIR']).name, named_key)
            self.assertNotEqual(canon_env['CURSOR_CONFIG_DIR'], named_env['CURSOR_CONFIG_DIR'])
            self.assertNotEqual(canon_env['TMPDIR'], named_env['TMPDIR'])

    # Bare names are resolved via PATH; keep this test independent of the host's node.exe.
    @patch('agent_hub.adapters.base.shutil.which', return_value=None)
    def test_native_node_launcher_and_existing_credentials(self, _which):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            credentials = root / 'credentials.json'
            credentials.write_text(json.dumps({'backendUrl': 'https://api2.cursor.sh', 'apiKey': 'test-key'}))
            credentials.chmod(0o600)
            (root / 'config.json').write_text(json.dumps({'agents': {'grok_build': {
                'executable': 'node.exe', 'args': ['index.js'], 'credentials_file': str(credentials)}}}))
            cursor = adapters(root)['grok_build']
            task = dict(workspace=td, log_dir=str(root/'data/logs/task'), mode='read_only', prompt='hello')
            self.assertEqual(cursor.command(task)[:2], ['node.exe', 'index.js'])
            self.assertEqual(cursor.version_command(), ['node.exe', 'index.js', '--version'])
            with patch('agent_hub.adapters.grok_build.CLI.run', return_value={}) as run:
                cursor.run(task, threading.Event(), lambda *args: None)
            isolated = run.call_args.args[0]
            self.assertEqual(isolated.command(task)[:2], ['node.exe', 'index.js'])
            self.assertEqual(isolated.env['CURSOR_API_KEY'], 'test-key')
            self.assertNotIn('test-key', (root/'config.json').read_text())
            cursor.env['CURSOR_API_KEY'] = 'explicit-key'
            with patch('agent_hub.adapters.grok_build.CLI.run', return_value={}) as run:
                cursor.run(task, threading.Event(), lambda *args: None)
            self.assertEqual(run.call_args.args[0].env['CURSOR_API_KEY'], 'explicit-key')

    def test_allowlist_mode_requires_explicit_configuration(self):
        task = dict(workspace='workspace', mode='read_only', prompt='hello')
        self.assertIn('enabled', GrokBuild('unused').command(task))
        cursor = GrokBuild('node.exe', args=['index.js'], sandbox='disabled')
        self.assertIn('disabled', cursor.command(task))
        with tempfile.TemporaryDirectory() as td:
            Path(td, 'config.json').write_text(json.dumps({'agents': {'grok_build': {
                'executable': 'node.exe', 'args': ['index.js'], 'sandbox': 'disabled'}}}))
            self.assertEqual(adapters(td)['grok_build'].sandbox, 'disabled')
        with self.assertRaises(HubError):
            GrokBuild('unused', sandbox='automatic')

    def test_only_terminal_success_is_result(self):
        c = GrokBuild('unused')
        result = dict(type='result', subtype='success', is_error=False, result='done', session_id='sid')
        self.assertEqual(c.parse(json.dumps(result))['answer'], 'done')
        for payload in [dict(result, is_error=True), dict(result, subtype='error'),
                        dict(result, session_id=None), {'type': 'assistant', 'result': 'done'}, []]:
            with self.subTest(payload=payload), self.assertRaises(HubError):
                c.parse(json.dumps(payload))

    def test_config_isolation_modes_and_resume(self):
        with tempfile.TemporaryDirectory() as td:
            task = dict(workspace=td, log_dir=str(Path(td)/'data/logs/task-a'), mode='read_only',
                        prompt='read', resume_session='native')
            c = GrokBuild('unused')
            with patch('agent_hub.adapters.grok_build.CLI.run', return_value={}) as run:
                c.run(task, threading.Event(), lambda *args: None)
            isolated = run.call_args.args[0]
            root = Path(isolated.env['CURSOR_CONFIG_DIR'])
            self.assertEqual(json.loads((root/'mcp.json').read_text()), {'mcpServers': {}})
            permissions = json.loads((root/'cli-config.json').read_text())['permissions']
            self.assertIn('Write(*)', permissions['deny'])
            self.assertIn('Shell(*)', permissions['deny'])
            self.assertIn('Mcp(*:*)', permissions['deny'])
            next_task = dict(task, log_dir=str(Path(td)/'data/logs/task-b'))
            with patch('agent_hub.adapters.grok_build.CLI.run', return_value={}) as next_run:
                c.run(next_task, threading.Event(), lambda *args: None)
            # 不因任务日志目录变化而丢失原生聊天。
            self.assertEqual(next_run.call_args.args[0].env['CURSOR_CONFIG_DIR'], str(root))
            args = c.command(task)
            self.assertIn('ask', args)
            self.assertIn('native', args)
            for flag in ('--force', '--approve-mcps', '--yolo'):
                self.assertNotIn(flag, args)
            blocked = Path(td).resolve() / '.cursor' / 'mcp.json'
            try:
                blocked.parent.mkdir()
                blocked.write_text('{}')
                with self.assertRaises(HubError) as error:
                    c.run(task, threading.Event(), lambda *args: None)
            except PermissionError:
                # Seatbelt denies creating a path named .cursor; the guard still keys off exists().
                real_exists = Path.exists
                def exists(self):
                    return self.resolve() == blocked or real_exists(self)
                with patch.object(Path, 'exists', exists), self.assertRaises(HubError) as error:
                    c.run(task, threading.Event(), lambda *args: None)
            self.assertEqual(error.exception.code, 'UNSAFE_PROJECT_CONFIG')

    def _make_git_worktree(self, root):
        repo = root / 'repo'
        wt = root / 'wt'
        # Seatbelt refuses a directory named .git (config/hooks). Keep the git dir beside it.
        git_dir = root / 'gitdir'
        repo.mkdir()
        def git(cwd, *args):
            return subprocess.run(['git', *args], cwd=cwd, check=True,
                                  capture_output=True, text=True).stdout.strip()
        git(repo, 'init', f'--separate-git-dir={git_dir}')
        git(repo, 'config', 'user.email', 'test@example.com')
        git(repo, 'config', 'user.name', 'Test')
        (repo / 'README.md').write_text('hello\n', encoding='utf-8')
        git(repo, 'add', 'README.md')
        git(repo, 'commit', '-m', 'init')
        git(repo, 'worktree', 'add', '-b', 'hub-test', str(wt))
        common_dir = Path(git(wt, 'rev-parse', '--git-common-dir'))
        common_dir = (common_dir if common_dir.is_absolute() else wt / common_dir).resolve()
        return wt.resolve(), common_dir

    def test_edit_worktree_sandbox_enabled_allows_shell_without_git_dir_access(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wt, git_common_dir = self._make_git_worktree(root)
            task = dict(workspace=str(wt), log_dir=str(root / 'data/logs/task-wt'),
                        mode='edit_worktree', prompt='run tests')
            c = GrokBuild('unused', sandbox='enabled')
            with patch('agent_hub.adapters.grok_build.CLI.run', return_value={}) as run:
                c.run(task, threading.Event(), lambda *args: None)
            isolated = run.call_args.args[0]
            cfg_dir = Path(isolated.env['CURSOR_CONFIG_DIR'])
            permissions = json.loads((cfg_dir / 'cli-config.json').read_text())['permissions']
            self.assertNotIn('Shell(*)', permissions['deny'])
            self.assertNotIn('Shell(*)', permissions['allow'])
            self.assertNotIn('Write(*)', permissions['deny'])
            self.assertIn('Mcp(*:*)', permissions['deny'])
            self.assertIn('WebFetch(*)', permissions['deny'])
            self.assertEqual(permissions['allow'], [f'Read({wt}/**)', f'Write({wt}/**)'])
            self.assertFalse(any(str(git_common_dir) in entry or '.git' in entry for entry in permissions['allow']))
            args = c.command(task)
            self.assertIn('--sandbox', args)
            self.assertEqual(args[args.index('--sandbox') + 1], 'enabled')
            self.assertNotIn('--add-dir', args)
            self.assertNotIn(str(git_common_dir), args)
            for flag in ('--mode', 'ask', '--force', '--yolo', '--approve-mcps'):
                self.assertNotIn(flag, args)

    def test_sandboxed_shell_gets_per_task_tmpdir_outside_workspace(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wt, _ = self._make_git_worktree(root)
            task = dict(workspace=str(wt), log_dir=str(root / 'data/logs/task-tmp'),
                        mode='edit_worktree', prompt='run tests')
            c = GrokBuild('unused', sandbox='enabled')
            with patch('agent_hub.adapters.grok_build.CLI.run', return_value={}) as run:
                c.run(task, threading.Event(), lambda *args: None)
            env = run.call_args.args[0].env
            tmpdir = Path(env['TMPDIR'])
            self.assertTrue(tmpdir.is_dir())
            self.assertEqual(tmpdir.stat().st_mode & 0o777, 0o700)
            self.assertFalse(tmpdir.is_relative_to(wt))
            self.assertEqual(tmpdir.parent.name, 'agent-hub-cursor')
            self.assertEqual(tmpdir.name, Path(env['CURSOR_CONFIG_DIR']).name)

            read_only = dict(task, mode='read_only', log_dir=str(root / 'data/logs/task-ro'))
            with patch('agent_hub.adapters.grok_build.CLI.run', return_value={}) as run:
                c.run(read_only, threading.Event(), lambda *args: None)
            self.assertNotIn('TMPDIR', run.call_args.args[0].env)

            explicit = '/custom/explicit-tmp'
            pinned = GrokBuild('unused', env={'TMPDIR': explicit}, sandbox='enabled')
            with patch('agent_hub.adapters.grok_build.CLI.run', return_value={}) as run:
                pinned.run(task, threading.Event(), lambda *args: None)
            self.assertEqual(run.call_args.args[0].env['TMPDIR'], explicit)

    def test_worktree_config_extension_keeps_shell_denied(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wt, _ = self._make_git_worktree(root)
            subprocess.run(['git', 'config', 'extensions.worktreeConfig', 'true'], cwd=wt, check=True)
            task = dict(workspace=str(wt), log_dir=str(root / 'data/logs/task-wtc'),
                        mode='edit_worktree', prompt='run tests')
            c = GrokBuild('unused', sandbox='enabled')
            with patch('agent_hub.adapters.grok_build.CLI.run', return_value={}) as run:
                c.run(task, threading.Event(), lambda *args: None)
            cfg_dir = Path(run.call_args.args[0].env['CURSOR_CONFIG_DIR'])
            permissions = json.loads((cfg_dir / 'cli-config.json').read_text())['permissions']
            self.assertIn('Shell(*)', permissions['deny'])
            self.assertIn(f'Write({wt}/**)', permissions['allow'])

    def test_read_only_still_denies_shell_for_enabled_and_disabled(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wt, git_common_dir = self._make_git_worktree(root)
            for sandbox in ('enabled', 'disabled'):
                with self.subTest(sandbox=sandbox):
                    task = dict(workspace=str(wt), log_dir=str(root / f'data/logs/ro-{sandbox}'),
                                mode='read_only', prompt='inspect')
                    c = GrokBuild('unused', sandbox=sandbox)
                    with patch('agent_hub.adapters.grok_build.CLI.run', return_value={}) as run:
                        c.run(task, threading.Event(), lambda *args: None)
                    cfg_dir = Path(run.call_args.args[0].env['CURSOR_CONFIG_DIR'])
                    permissions = json.loads((cfg_dir / 'cli-config.json').read_text())['permissions']
                    self.assertIn('Shell(*)', permissions['deny'])
                    self.assertIn('Write(*)', permissions['deny'])
                    self.assertIn('Mcp(*:*)', permissions['deny'])
                    self.assertIn('WebFetch(*)', permissions['deny'])
                    self.assertNotIn(f'Write({git_common_dir}/**)', permissions['allow'])
                    args = c.command(task)
                    self.assertIn('--mode', args)
                    self.assertIn('ask', args)
                    for flag in ('--add-dir', '--force', '--yolo', '--approve-mcps'):
                        self.assertNotIn(flag, args)

    def test_edit_worktree_sandbox_disabled_allows_shell_and_skips_worktree_config_check(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wt = (root / 'wt').resolve()
            wt.mkdir()
            task = dict(workspace=str(wt), log_dir=str(root / 'data/logs/edit-disabled'),
                        mode='edit_worktree', prompt='run tests')
            c = GrokBuild('unused', sandbox='disabled')
            with patch.object(GrokBuild, '_worktree_config_enabled', side_effect=AssertionError('must not be called')) as wtc, \
                 patch('agent_hub.adapters.grok_build.CLI.run', return_value={}) as run:
                c.run(task, threading.Event(), lambda *args: None)
            wtc.assert_not_called()
            isolated = run.call_args.args[0]
            self.assertNotIn('TMPDIR', isolated.env)
            cfg_dir = Path(isolated.env['CURSOR_CONFIG_DIR'])
            permissions = json.loads((cfg_dir / 'cli-config.json').read_text())['permissions']
            self.assertEqual(permissions['allow'], [f'Read({wt}/**)', f'Write({wt}/**)', 'Shell(*)'])
            self.assertEqual(permissions['deny'], ['Mcp(*:*)', 'WebFetch(*)'])
            self.assertNotIn('Shell(*)', permissions['deny'])
            args = isolated.command(task)
            self.assertEqual(args[args.index('--sandbox') + 1], 'disabled')
            self.assertIn('--force', args)
            for flag in ('--mode', 'ask', '--add-dir', '--approve-mcps'):
                self.assertNotIn(flag, args)

    def test_sandbox_enabled_edit_worktree_behavior_unchanged(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wt = (root / 'wt').resolve()
            wt.mkdir()
            user_temp = root / 'user-temp'
            task = dict(workspace=str(wt), log_dir=str(root / 'data/logs/edit-enabled'),
                        mode='edit_worktree', prompt='run tests')
            c = GrokBuild('unused', sandbox='enabled')
            with patch.object(GrokBuild, '_worktree_config_enabled', return_value=False) as wtc, \
                 patch.object(GrokBuild, '_user_temp_dir', return_value=str(user_temp)), \
                 patch('agent_hub.adapters.grok_build.CLI.run', return_value={}) as run:
                c.run(task, threading.Event(), lambda *args: None)
            wtc.assert_called_once_with(wt)
            isolated = run.call_args.args[0]
            self.assertIn('TMPDIR', isolated.env)
            cfg_dir = Path(isolated.env['CURSOR_CONFIG_DIR'])
            permissions = json.loads((cfg_dir / 'cli-config.json').read_text())['permissions']
            self.assertEqual(permissions['allow'], [f'Read({wt}/**)', f'Write({wt}/**)'])
            self.assertEqual(permissions['deny'], ['Mcp(*:*)', 'WebFetch(*)'])
            args = isolated.command(task)
            self.assertEqual(args[args.index('--sandbox') + 1], 'enabled')
            for flag in ('--mode', 'ask', '--force', '--yolo', '--approve-mcps'):
                self.assertNotIn(flag, args)

    def test_permission_policy_reflects_mode_and_sandbox(self):
        enabled = GrokBuild('unused', sandbox='enabled')
        edit_enabled = enabled.permission_policy('edit_worktree')
        self.assertEqual(edit_enabled['enforced_by'], 'grok_build_mode_and_permissions')
        self.assertTrue(edit_enabled['enforced'])
        self.assertTrue(edit_enabled['allows_commands'])
        self.assertTrue(edit_enabled['allows_write'])
        self.assertTrue(edit_enabled['allows_file_read'])
        self.assertFalse(edit_enabled['os_sandbox'])
        self.assertEqual(edit_enabled['workspace'], 'git_worktree')
        self.assertIn('Seatbelt', edit_enabled['scope_note'])
        self.assertIn('.git', edit_enabled['scope_note'])
        self.assertIn('git commit', edit_enabled['scope_note'])
        self.assertIn('config/hooks/info', edit_enabled['scope_note'])

        ro_enabled = enabled.permission_policy('read_only')
        self.assertEqual(ro_enabled['enforced_by'], 'grok_build_mode_and_permissions')
        self.assertTrue(ro_enabled['enforced'])
        self.assertFalse(ro_enabled['allows_commands'])
        self.assertFalse(ro_enabled['allows_write'])
        self.assertEqual(ro_enabled['workspace'], 'original')

        disabled = GrokBuild('unused', sandbox='disabled')
        edit_disabled = disabled.permission_policy('edit_worktree')
        self.assertEqual(edit_disabled['enforced_by'], 'none')
        self.assertFalse(edit_disabled['enforced'])
        self.assertTrue(edit_disabled['allows_commands'])
        self.assertTrue(edit_disabled['allows_write'])
        self.assertTrue(edit_disabled['allows_file_read'])
        self.assertFalse(edit_disabled['os_sandbox'])
        self.assertEqual(edit_disabled['workspace'], 'git_worktree')
        self.assertIn('无沙箱', edit_disabled['scope_note'])
        self.assertIn('未经验证', edit_disabled['scope_note'])
        self.assertIn('请勿依赖', edit_disabled['scope_note'])
        self.assertNotIn('仍拒绝', edit_disabled['scope_note'])
        self.assertIn('可信代码', edit_disabled['scope_note'])

        ro_disabled = disabled.permission_policy('read_only')
        self.assertEqual(ro_disabled['enforced_by'], 'grok_build_mode_and_permissions')
        self.assertTrue(ro_disabled['enforced'])
        self.assertFalse(ro_disabled['allows_commands'])
        self.assertFalse(ro_disabled['allows_write'])
        self.assertFalse(ro_disabled['os_sandbox'])
        self.assertEqual(ro_disabled['workspace'], 'original')

    def test_conflicting_args_are_rejected(self):
        for bad_args in (
            ['--force'],
            ['-f'],
            ['-fp'],
            ['--force=true'],
            ['--yolo'],
            ['--auto-review'],
            ['--approve-mcps'],
            ['--sandbox', 'disabled'],
            ['--sandbox=disabled'],
            ['--mode', 'plan'],
            ['--mode=ask'],
            ['--plan'],
            ['--add-dir', '/tmp'],
            ['--add-dir=/tmp'],
            ['--plugin-dir', '/tmp/p'],
            ['--workspace', '/tmp/w'],
            ['--'],
            ['-w'],
            ['-w', 'wt-1'],
            ['-w=wt-1'],
            ['-wwt1'],
            ['-pw'],
            ['-wp'],
            ['--worktree'],
            ['--worktree', 'wt-1'],
            ['--worktree=wt-1'],
            ['--worktree-base', 'main'],
            ['--worktree-base=main'],
            ['--skip-worktree-setup'],
            ['--model', 'claude-opus-5-5-medium', '--force'],
        ):
            with self.subTest(bad_args=bad_args), self.assertRaises(HubError) as caught:
                GrokBuild('unused', args=bad_args)
            self.assertEqual(caught.exception.code, 'INVALID_CONFIG')

        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / 'config.json'
            for bad in (
                {'grok_build': {'executable': 'cursor-agent', 'args': ['--force']}},
                {'cursor_claude': {'kind': 'grok_build', 'executable': 'cursor-agent',
                                   'args': ['--sandbox=disabled']}},
                {'grok_build': {'executable': 'cursor-agent', 'args': ['--']}},
                {'cursor_claude': {'kind': 'grok_build', 'executable': 'cursor-agent',
                                   'args': ['-w', 'other']}},
            ):
                cfg.write_text(json.dumps({'agents': bad}), encoding='utf-8')
                with self.subTest(bad=bad), self.assertRaises(HubError) as caught:
                    adapters(td)
                self.assertEqual(caught.exception.code, 'INVALID_CONFIG')

        # 合法参数照常允许。
        ok = GrokBuild('unused', args=['--model', 'claude-opus-5-5-medium', '--output-format', 'stream-json',
                                       '-p', '--trust', '-H', 'X-Test: 1'])
        self.assertEqual(ok.args, ['--model', 'claude-opus-5-5-medium', '--output-format', 'stream-json',
                                   '-p', '--trust', '-H', 'X-Test: 1'])


class GrokBotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.bot = GrokBot('Hub Worker', state_file=self.root/'remote.json', env={'CURSOR_API_KEY': 'fixture'})
        self.task = dict(id=uuid.uuid4().hex, prompt='hello', deadline=time.time()+10)
        self.sid = str(uuid.uuid4())
        self.calls = []
        self.events = []

    def tearDown(self):
        self.tmp.cleanup()

    def page(self, cursor='10', entries=None, busy=False):
        return dict(entries=entries or [], latestUpdatedSeq=cursor,
                    turn=dict(idle=not busy, inFlight=busy, queued=0))

    def responses(self, pages, send=None):
        pages = iter(pages)
        def request(method, path, body, timeout):
            self.calls.append((method, path, body))
            if path == '/v0/grokbot/sessions':
                return dict(id=self.sid, name='Hub Worker', latestUpdatedSeq='10')
            if method == 'POST':
                if isinstance(send, Exception):
                    raise send
                return send or {'delivery': 'accepted_temporal'}
            return next(pages, self.page())
        self.bot.request = request

    def run_bot(self, cancel=None):
        return self.bot.run(self.task, cancel or threading.Event(), lambda *e: self.events.append(e))

    def test_only_new_delivered_assistant_completion_finishes(self):
        marker = '[HUB-END:' + self.task['id'] + ']'
        entries = [dict(seq='9', updatedSeq='9', kind='send-message', role='assistant', text=marker),
                   dict(seq='11', updatedSeq='12', kind='thought', role='assistant', text=marker),
                   dict(seq='12', updatedSeq='13', kind='send-message', role='user', text=marker),
                   dict(seq='13', updatedSeq='14', kind='send-message', role='assistant', text='actual\n'+marker)]
        self.responses([self.page(), self.page('14', entries, True)] + [self.page('14')]*4)
        result = self.run_bot()
        self.assertEqual(result['answer'], 'actual\n'+marker)
        self.assertFalse(self.bot.state_file.exists())
        self.assertEqual(len([c for c in self.calls if c[1].endswith('/messages')]), 1)
        self.assertIn(('accepted', {'baseline': 10}), self.events)

    def test_public_progress_messages_dedup_and_ignore_thought(self):
        marker = '[HUB-END:' + self.task['id'] + ']'
        progress = dict(seq='20', updatedSeq='21', kind='send-message', role='assistant', text='working')
        revised = dict(seq='20', updatedSeq='22', kind='send-message', role='assistant', text='working more')
        thought = dict(seq='21', updatedSeq='23', kind='thought', role='assistant', text='secret thought')
        final = dict(seq='22', updatedSeq='24', kind='send-message', role='assistant', text='done\n'+marker)
        self.responses([
            self.page(),
            self.page('21', [progress], True),
            self.page('22', [revised], True),
            self.page('24', [thought, final], True),
        ] + [self.page('24')] * 4)
        result = self.run_bot()
        self.assertEqual(result['answer'], 'done\n'+marker)
        messages = [payload for kind, payload in self.events if kind == 'message']
        self.assertFalse(any('secret thought' in (m.get('message') or '') for m in messages))
        # seq 20 revised once: first then higher revision.
        seq20 = [m for m in messages if m.get('provider_message_id') == '20']
        self.assertGreaterEqual(len(seq20), 1)
        self.assertEqual(seq20[-1]['provider_revision'], 22)

    def test_busy_bot_does_not_send(self):
        self.responses([self.page(busy=True)])
        with self.assertRaises(HubError) as error:
            self.run_bot()
        self.assertEqual(error.exception.code, 'WORKSPACE_BUSY')
        self.assertFalse(any(c[1].endswith('/messages') for c in self.calls))

    def test_pinned_existing_session_never_gets_or_creates_a_bot(self):
        self.bot.session_id = self.sid
        self.responses([self.page(busy=True)])
        with self.assertRaises(HubError) as error:
            self.run_bot()
        self.assertEqual(error.exception.code,'WORKSPACE_BUSY')
        self.assertFalse(any(c[1]=='/v0/grokbot/sessions' for c in self.calls))

    def test_pinned_session_cannot_resume_another_session(self):
        self.bot.session_id = self.sid
        self.task['resume_session'] = 'another-session'
        self.responses([])
        with self.assertRaises(HubError) as error:
            self.run_bot()
        self.assertEqual(error.exception.code,'SESSION_UNAVAILABLE')
        self.assertFalse(self.calls)

    def test_session_aliases_share_lock_and_block_each_other(self):
        env = dict(CURSOR_API_KEY='fixture',AGENT_SERVE_CONFIG_DIR=str(self.root))
        first = GrokBot('first alias',env=env,session_id=self.sid)
        second = GrokBot('second alias',env=env,session_id=self.sid)
        self.assertEqual(first.state_file,second.state_file)
        first.reserve(self.task,self.sid)
        with self.assertRaises(HubError) as error:
            second.run(self.task,threading.Event(),lambda *args:None)
        self.assertEqual(error.exception.code,'REMOTE_STATE_UNKNOWN')

    def test_old_name_lock_is_not_silently_ignored_when_pinning_session(self):
        env = dict(CURSOR_API_KEY='fixture',AGENT_SERVE_CONFIG_DIR=str(self.root))
        old = self.root/('hub-grokbot-'+hashlib.sha256(b'old alias').hexdigest()[:16]+'.json')
        old.write_text(json.dumps(dict(task_id='old',session_id=self.sid,bot_name='old alias')))
        bot = GrokBot('new alias',env=env,session_id=self.sid)
        with self.assertRaises(HubError) as error:
            bot.run(self.task,threading.Event(),lambda *args:None)
        self.assertEqual(error.exception.code,'REMOTE_STATE_UNKNOWN')
        self.assertTrue(old.exists())

    def test_send_uncertainty_is_never_retried_and_blocks_next_task(self):
        self.responses([self.page()], OSError('disconnected'))
        with self.assertRaises(HubError) as error:
            self.run_bot()
        self.assertEqual(error.exception.code, 'DELIVERY_UNKNOWN')
        self.assertEqual(len([c for c in self.calls if c[1].endswith('/messages')]), 1)
        self.assertTrue(self.bot.state_file.exists())
        previous = len(self.calls)
        with self.assertRaises(HubError) as error:
            self.run_bot()
        self.assertEqual(error.exception.code, 'REMOTE_STATE_UNKNOWN')
        self.assertEqual(len(self.calls), previous)

    def test_idle_and_old_replies_do_not_mean_success(self):
        marker = '[HUB-END:other]'
        self.responses([self.page(), self.page('11', [dict(seq='11',updatedSeq='11',
            kind='send-message',role='assistant',text=marker)])] + [self.page('11')]*4)
        count = 0
        def checkpoint(task, cancel):
            nonlocal count
            count += 1
            if count > 12:
                raise HubError('TIMED_OUT', 'fixture deadline')
        self.bot.checkpoint = checkpoint
        self.bot.cancellation_timeout = .001
        with self.assertRaises(HubError) as error:
            self.run_bot()
        self.assertEqual(error.exception.code, 'TIMED_OUT')
        self.assertTrue(self.bot.state_file.exists())

    def test_cancel_after_send_confirms_interrupt_and_idle(self):
        cancel = threading.Event()
        self.responses([self.page()])
        original = self.bot.request
        cancelled_pages = None
        def request(*args):
            nonlocal cancelled_pages
            if cancelled_pages is not None and args[0] == 'GET':
                self.calls.append(args[:3])
                return next(cancelled_pages)
            result = original(*args)
            if args[1].endswith('/messages'):
                entry = dict(seq='11',updatedSeq='11',kind='message',role='user',text=args[2]['text'])
                cancelled_pages = iter([self.page('11',[entry],True),self.page('11',busy=True)]+[self.page('11')]*4)
                cancel.set()
            return result
        self.bot.request = request
        with patch('agent_hub.adapters.grokbot.time.sleep'), self.assertRaises(HubError) as error:
            self.run_bot(cancel)
        self.assertEqual(error.exception.code, 'CANCELLED')
        self.assertFalse(self.bot.state_file.exists())
        self.assertTrue(error.exception.details['remote_cancelled'])
        self.assertEqual(len([c for c in self.calls if c[1].endswith('/interrupt')]),1)
        self.assertEqual(error.exception.details['cancellation_evidence']['idle_polls'],4)

    def cancellation_fixture(self, pages):
        prompt = 'exact submitted prompt'
        self.bot.reserve(self.task,self.sid)
        context = dict(sid=self.sid,baseline=10,prompt=prompt,accepted=True)
        own = dict(seq='11',updatedSeq='11',kind='message',role='user',text=prompt)
        self.responses([self.page('11',[own],True)]+pages)
        return context

    def test_interrupt_acknowledgement_without_idle_is_not_confirmation(self):
        context = self.cancellation_fixture([self.page('11',busy=True)]*20)
        self.bot.cancellation_timeout = 1
        ticks = itertools.count()
        with patch('agent_hub.adapters.grokbot.time.sleep'), \
             patch('agent_hub.adapters.grokbot.time.monotonic', side_effect=lambda: next(ticks)*.1):
            result = self.bot.cancel_remote(self.task,context)
        self.assertFalse(result['remote_cancelled'])
        self.assertTrue(result['interrupt_acknowledged'])
        self.assertTrue(self.bot.state_file.exists())
        self.assertEqual(len([c for c in self.calls if c[1].endswith('/interrupt')]),1)

    def test_interrupt_is_never_retried_on_uncertain_delivery(self):
        context = self.cancellation_fixture([self.page('11',busy=True)])
        original = self.bot.request
        def request(*args):
            if args[1].endswith('/interrupt'):
                self.calls.append(args[:3])
                raise OSError('connection lost')
            return original(*args)
        self.bot.request = request
        with patch('agent_hub.adapters.grokbot.time.sleep'):
            result = self.bot.cancel_remote(self.task,context)
        self.assertFalse(result['remote_cancelled'])
        self.assertTrue(result['interrupt_requested'])
        self.assertFalse(result['interrupt_acknowledged'])
        self.assertEqual(len([c for c in self.calls if c[1].endswith('/interrupt')]),1)
        self.assertTrue(self.bot.state_file.exists())

    def test_foreign_message_prevents_session_interrupt(self):
        foreign = dict(seq='12',updatedSeq='12',kind='message',role='user',text='human next turn')
        context = self.cancellation_fixture([self.page('12',[foreign],True)])
        with patch('agent_hub.adapters.grokbot.time.sleep'):
            result = self.bot.cancel_remote(self.task,context)
        self.assertFalse(result['remote_cancelled'])
        self.assertFalse(any(c[1].endswith('/interrupt') for c in self.calls))
        self.assertTrue(self.bot.state_file.exists())

    def test_changed_lock_prevents_interrupt_or_clearing_another_task(self):
        context = self.cancellation_fixture([])
        self.bot.state_file.write_text(json.dumps(dict(task_id='other',session_id=self.sid,bot_name=self.bot.name)))
        result = self.bot.cancel_remote(self.task,context)
        self.assertFalse(result['remote_cancelled'])
        self.assertFalse(self.calls)
        self.assertTrue(self.bot.state_file.exists())

    def test_idle_without_interrupt_can_confirm_already_finished(self):
        completion = dict(seq='12',updatedSeq='12',kind='send-message',text='done\n[HUB-END:'+self.task['id']+']')
        context = self.cancellation_fixture([self.page('12',[completion])]+[self.page('12')]*4)
        with patch('agent_hub.adapters.grokbot.time.sleep'):
            result = self.bot.cancel_remote(self.task,context)
        self.assertTrue(result['remote_cancelled'])
        self.assertFalse(result['interrupt_requested'])
        self.assertEqual(result['cancellation_evidence']['stop_reason'],'already_idle')
        self.assertFalse(self.bot.state_file.exists())

    def test_pre_start_idle_cannot_clear_lock_before_late_busy_turn(self):
        prompt = 'exact submitted prompt'
        context = self.cancellation_fixture([])
        own = dict(seq='11',updatedSeq='11',kind='message',role='user',text=prompt)
        self.responses([self.page('11',[own])]+[self.page('11')]*4+
                       [self.page('11',busy=True)]+[self.page('11')]*4)
        with patch('agent_hub.adapters.grokbot.time.sleep'):
            result = self.bot.cancel_remote(self.task,context)
        self.assertTrue(result['remote_cancelled'])
        self.assertTrue(result['interrupt_requested'])
        self.assertEqual(result['cancellation_evidence']['stop_reason'],'interrupt')

    def test_unknown_acceptance_cannot_interrupt(self):
        self.bot.reserve(self.task,self.sid)
        result = self.bot.cancel_remote(self.task,{})
        self.assertFalse(result['remote_cancelled'])
        self.assertFalse(self.calls)
        self.assertTrue(self.bot.state_file.exists())

    def test_resume_cannot_switch_named_session(self):
        self.task['resume_session'] = str(uuid.uuid4())
        self.responses([])
        with self.assertRaises(HubError) as error:
            self.run_bot()
        self.assertEqual(error.exception.code, 'SESSION_UNAVAILABLE')
        self.assertFalse(any(c[1].endswith('/messages') for c in self.calls))

    def test_read_failure_after_acceptance_keeps_remote_unknown(self):
        self.responses([self.page()])
        request = self.bot.request
        def disconnected(*args):
            if self.bot.state_file.exists() and args[0] == 'GET':
                raise OSError('read failure')
            return request(*args)
        self.bot.request = disconnected
        with self.assertRaises(HubError) as error:
            self.run_bot()
        self.assertEqual(error.exception.code, 'REMOTE_STATE_UNKNOWN')
        self.assertTrue(self.bot.state_file.exists())

    def test_malformed_history_fails_closed(self):
        for page in [dict(entries=[], latestUpdatedSeq='oops', turn={}),
                     self.page(entries=[{'seq':'bad','updatedSeq':'1'}]),
                     dict(self.page(), turn={'idle':True, 'inFlight':False, 'queued':False})]:
            with self.subTest(page=page), self.assertRaises(HubError):
                GrokBot.page(page)

    def test_real_api_empty_cursor_and_numeric_session(self):
        self.sid = '12247914'
        self.assertEqual(GrokBot.page(self.page('-1'))[1], '-1')
        self.responses([self.page(busy=True)])
        with self.assertRaises(HubError) as error:
            self.run_bot()
        self.assertEqual(error.exception.code, 'WORKSPACE_BUSY')


class EntryTests(unittest.TestCase):
    def test_opt_in_config_and_defaults(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.assertEqual(adapters(root), {})
            (root/'config.json').write_text(json.dumps({'agents':{
                'grok_build':{'executable':'unused'},'grokbot':{'bot_name':'Hub Worker','session_id':'12345'}}}))
            loaded = adapters(root)
            self.assertEqual(set(loaded), {'grok_build','grokbot'})
            self.assertEqual(loaded['grokbot'].session_id,'12345')
            self.assertEqual(loaded['grokbot'].state_file,
                             GrokBot('Hub Worker',session_id='12345').state_file)

    def test_rpc_reads_json_from_stdin_and_calls_only_named_tool(self):
        with patch('sys.argv', ['agent-hub','rpc','get_result','--arguments','-']), \
             patch('sys.stdin', io.StringIO('{"task_id":"one"}')), \
             patch('sys.stdout', new_callable=io.StringIO) as output, \
             patch('agent_hub.client.Client') as client:
            client.return_value.call.return_value = {'ready':False}
            main()
            client.return_value.call.assert_called_once_with('get_result',{'task_id':'one'})
            self.assertEqual(json.loads(output.getvalue()),{'ready':False})

    def test_rpc_rejects_non_object_or_unknown_tool_before_client(self):
        for argv in [['rpc','get_result','--arguments','[]'], ['rpc','shutdown'], ['rpc']]:
            with self.subTest(argv=argv), patch('sys.argv',['agent-hub']+argv), \
                 patch('sys.stderr', new_callable=io.StringIO), patch('agent_hub.client.Client') as client:
                with self.assertRaises(SystemExit):
                    main()
                client.assert_not_called()
