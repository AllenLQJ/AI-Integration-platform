import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_hub.adapters.antigravity import Antigravity
from agent_hub.adapters.claude import Claude
from agent_hub.adapters.codex import Codex
from agent_hub.adapters.command import Command
from agent_hub.adapters.grok_build import GrokBuild
from agent_hub.adapters.grokbot import GrokBot
from agent_hub.adapters.muse import Muse
from agent_hub.adapters.remote import Remote
from agent_hub.config import adapters, resolve_agent_isolation
from agent_hub.models import HubError
from agent_hub.workspaces import (
    CloneBackend,
    ISOLATION_BACKENDS,
    IsolationBackend,
    Workspaces,
    WorktreeBackend,
    task_isolation,
)
from hub_fixtures import git


def _write_config(root, data):
    (Path(root) / 'config.json').write_text(json.dumps(data), encoding='utf-8')


class IsolationConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_adapter_default_and_supported_isolation_declarations(self):
        self.assertEqual(Command.default_isolation, 'worktree')
        self.assertEqual(tuple(Command.supported_isolation), ('worktree', 'clone'))
        for cls in (Codex, Claude, GrokBuild, Antigravity, Remote, Muse, GrokBot):
            self.assertEqual(cls.default_isolation, 'worktree')
            self.assertEqual(tuple(cls.supported_isolation), ('worktree',))

    def test_omitted_isolation_uses_adapter_default_worktree(self):
        _write_config(self.root, {
            'agents': {
                'codex': {'executable': sys.executable},
                'claude': {'executable': sys.executable},
                'grok_build': {'executable': sys.executable},
                'antigravity': {'executable': sys.executable},
                'cmd_tool': {'kind': 'command', 'args': ['-c', 'print("ok")'], 'modes': ['edit_worktree']},
                'win_box': {
                    'kind': 'remote', 'ssh_host': 'example', 'python': '/usr/bin/python3',
                    'data_dir': '/tmp/hub', 'agent': 'codex', 'cwd': '/tmp/repo',
                    'mode': 'edit_worktree', 'platform': 'linux',
                },
            }
        })
        loaded = adapters(self.root)
        for name in ('codex', 'claude', 'grok_build', 'antigravity', 'cmd_tool', 'win_box'):
            self.assertEqual(loaded[name].isolation, 'worktree')

    def test_explicit_worktree_accepted_including_command_adapter(self):
        _write_config(self.root, {
            'agents': {
                'codex': {'executable': sys.executable, 'isolation': 'worktree'},
                'cmd_tool': {
                    'kind': 'command', 'args': ['-c', 'print("ok")'],
                    'modes': ['edit_worktree'], 'isolation': 'worktree',
                },
            }
        })
        loaded = adapters(self.root)
        self.assertEqual(loaded['codex'].isolation, 'worktree')
        self.assertEqual(loaded['cmd_tool'].isolation, 'worktree')

    def test_clone_rejected_for_cli_adapters_until_t5(self):
        for name in ('codex', 'claude', 'grok_build', 'antigravity'):
            with self.subTest(agent=name):
                _write_config(self.root, {
                    'agents': {name: {'executable': sys.executable, 'isolation': 'clone'}},
                })
                with self.assertRaises(HubError) as ctx:
                    adapters(self.root)
                self.assertEqual(ctx.exception.code, 'INVALID_CONFIG')
                self.assertIn('T5 完成前不支持', str(ctx.exception))

    def test_clone_accepted_for_command_and_test_only_fake_adapter(self):
        _write_config(self.root, {
            'agents': {
                'cmd_tool': {
                    'kind': 'command', 'args': ['-c', 'print("ok")'],
                    'modes': ['edit_worktree'], 'isolation': 'clone',
                },
            }
        })
        self.assertEqual(adapters(self.root)['cmd_tool'].isolation, 'clone')

        class FakeCloneAdapter:
            default_isolation = 'worktree'
            supported_isolation = ('worktree', 'clone')

        self.assertEqual(resolve_agent_isolation('fake', {'isolation': 'clone'}, FakeCloneAdapter()), 'clone')

    def test_container_rejected_as_not_implemented(self):
        _write_config(self.root, {
            'agents': {
                'codex': {'executable': sys.executable, 'isolation': 'container'},
            }
        })
        with self.assertRaises(HubError) as ctx:
            adapters(self.root)
        self.assertEqual(ctx.exception.code, 'INVALID_CONFIG')
        self.assertIn('container', str(ctx.exception))
        self.assertIn('尚未实现', str(ctx.exception))

    def test_unknown_and_non_string_isolation_rejected(self):
        for bad in ('docker', '', 'WORKTREE', 123, True, ['worktree']):
            with self.subTest(bad=bad):
                _write_config(self.root, {
                    'agents': {
                        'codex': {'executable': sys.executable, 'isolation': bad},
                    }
                })
                with self.assertRaises(HubError) as ctx:
                    adapters(self.root)
                self.assertEqual(ctx.exception.code, 'INVALID_CONFIG')

    def test_supported_isolation_rejects_disallowed_value(self):
        _write_config(self.root, {
            'agents': {
                'win_box': {
                    'kind': 'remote', 'ssh_host': 'example', 'python': '/usr/bin/python3',
                    'data_dir': '/tmp/hub', 'agent': 'codex', 'cwd': '/tmp/repo',
                    'mode': 'edit_worktree', 'platform': 'linux',
                    'isolation': 'clone',
                },
            }
        })
        with self.assertRaises(HubError) as ctx:
            adapters(self.root)
        self.assertEqual(ctx.exception.code, 'INVALID_CONFIG')
        self.assertIn('不支持', str(ctx.exception))

    def test_resolve_agent_isolation_checks_custom_adapter_supported_list(self):
        class CloneOnlyAdapter:
            default_isolation = 'worktree'
            supported_isolation = ('clone',)

        with self.assertRaises(HubError) as ctx:
            resolve_agent_isolation('custom', {'isolation': 'worktree'}, CloneOnlyAdapter())
        self.assertEqual(ctx.exception.code, 'INVALID_CONFIG')
        self.assertIn('不支持', str(ctx.exception))

        class Wrapper:
            def __init__(self, inner):
                self._executor = inner

        with self.assertRaises(HubError) as ctx2:
            resolve_agent_isolation('wrapped', {}, Wrapper(CloneOnlyAdapter()))
        self.assertEqual(ctx2.exception.code, 'INVALID_CONFIG')
        self.assertIn('不支持', str(ctx2.exception))

    def test_missing_isolation_key_uses_default_explicit_null_rejected(self):
        class Adapter:
            default_isolation = 'worktree'
            supported_isolation = ('worktree',)

        self.assertEqual(resolve_agent_isolation('codex', {}, Adapter()), 'worktree')
        self.assertEqual(resolve_agent_isolation('codex', {'executable': 'x'}, Adapter()), 'worktree')
        for bad in (None, 1, True, ['worktree']):
            with self.subTest(bad=bad):
                with self.assertRaises(HubError) as ctx:
                    resolve_agent_isolation('codex', {'isolation': bad}, Adapter())
                self.assertEqual(ctx.exception.code, 'INVALID_CONFIG')

        _write_config(self.root, {'agents': {'codex': {'executable': sys.executable}}})
        self.assertEqual(adapters(self.root)['codex'].isolation, 'worktree')
        _write_config(self.root, {
            'agents': {'codex': {'executable': sys.executable, 'isolation': None}},
        })
        with self.assertRaises(HubError) as ctx:
            adapters(self.root)
        self.assertEqual(ctx.exception.code, 'INVALID_CONFIG')

    def test_plugin_null_isolation_rejected_before_create(self):
        calls = []

        class FakePlugin:
            default_isolation = 'worktree'
            supported_isolation = ('worktree',)

        def fake_load(name, item, root):
            calls.append(name)
            return FakePlugin()

        with patch('agent_hub.plugins.load_plugin', fake_load):
            _write_config(self.root, {
                'agents': {'custom': {'kind': 'plugin', 'plugin': 'echo'}},
            })
            loaded = adapters(self.root)
            self.assertEqual(calls, ['custom'])
            self.assertEqual(loaded['custom'].isolation, 'worktree')

            calls.clear()
            for bad in (None, 'container', '', 1):
                with self.subTest(bad=bad):
                    _write_config(self.root, {
                        'agents': {'custom': {'kind': 'plugin', 'plugin': 'echo', 'isolation': bad}},
                    })
                    with self.assertRaises(HubError) as ctx:
                        adapters(self.root)
                    self.assertEqual(ctx.exception.code, 'INVALID_CONFIG')
                    self.assertEqual(calls, [])

            # Plugin declaring only worktree still rejects isolation=clone after load.
            _write_config(self.root, {
                'agents': {'custom': {'kind': 'plugin', 'plugin': 'echo', 'isolation': 'clone'}},
            })
            with self.assertRaises(HubError) as ctx:
                adapters(self.root)
            self.assertEqual(ctx.exception.code, 'INVALID_CONFIG')
            self.assertIn('不支持', str(ctx.exception))

    def test_disabled_agent_is_skipped(self):
        _write_config(self.root, {
            'agents': {
                'codex': {'executable': sys.executable, 'enabled': False, 'isolation': 'container'},
            }
        })
        self.assertEqual(adapters(self.root), {})


class WorkspaceIsolationDispatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init')
        git(self.repo, 'config', 'user.email', 'test@example.com')
        git(self.repo, 'config', 'user.name', 'test')
        (self.repo / 'a.txt').write_text('hello\n', encoding='utf-8')
        git(self.repo, 'add', 'a.txt')
        git(self.repo, 'commit', '-m', 'init')

    def test_registry_contains_worktree_and_clone(self):
        self.assertIs(ISOLATION_BACKENDS['worktree'], WorktreeBackend)
        self.assertIs(ISOLATION_BACKENDS['clone'], CloneBackend)

    def test_prepare_writes_workspace_isolation_for_all_modes(self):
        ws = Workspaces(self.root / 'data')
        ro = ws.prepare({'id': 't-ro', 'cwd': str(self.repo), 'mode': 'read_only'})
        self.assertEqual(ro['workspace_isolation'], 'worktree')

        prepared = ws.prepare({'id': 't-wt', 'cwd': str(self.repo), 'mode': 'edit_worktree'})
        self.assertEqual(prepared['workspace_isolation'], 'worktree')

        continued = ws.prepare(dict(prepared, id='t-wt-2', cwd=str(self.repo), mode='edit_worktree'))
        self.assertEqual(continued['workspace_isolation'], 'worktree')

    def test_task_record_missing_key_defaults_explicit_invalid_fails(self):
        self.assertEqual(task_isolation({'id': 'old'}), 'worktree')
        ws = Workspaces(self.root / 'data')
        self.assertIsInstance(ws.backend_for({'id': 'old', 'cwd': str(self.repo)}), WorktreeBackend)

        prepared = ws.prepare({'id': 'keep-null', 'cwd': str(self.repo), 'mode': 'edit_worktree'})
        backend = WorktreeBackend(self.root / 'data')
        missing = dict(prepared, id='keep-null', cwd=str(self.repo), mode='edit_worktree')
        missing.pop('workspace_isolation')
        self.assertEqual(backend.prepare(missing)['workspace_isolation'], 'worktree')

        for bad in (None, '', 1, True, ['worktree']):
            with self.subTest(bad=bad):
                with self.assertRaises(HubError) as ctx:
                    task_isolation({'workspace_isolation': bad})
                self.assertEqual(ctx.exception.code, 'INVALID_WORKSPACE')
                with self.assertRaises(HubError) as ctx2:
                    ws.backend_for({'id': 'bad', 'workspace_isolation': bad})
                self.assertEqual(ctx2.exception.code, 'INVALID_WORKSPACE')
                poisoned = dict(prepared, id='keep-null', cwd=str(self.repo), mode='edit_worktree',
                                workspace_isolation=bad)
                with self.assertRaises(HubError) as ctx3:
                    backend.prepare(poisoned)
                self.assertEqual(ctx3.exception.code, 'INVALID_WORKSPACE')

    def test_legacy_task_without_workspace_isolation_defaults_to_worktree(self):
        ws = Workspaces(self.root / 'data')
        prepared = ws.prepare({'id': 'legacy-1', 'cwd': str(self.repo), 'mode': 'edit_worktree'})
        legacy_task = dict(prepared, id='legacy-1', cwd=str(self.repo), mode='edit_worktree')
        legacy_task.pop('workspace_isolation', None)

        self.assertEqual(task_isolation(legacy_task), 'worktree')
        self.assertIsInstance(ws.backend_for(legacy_task), WorktreeBackend)

        target = Path(legacy_task['workspace'])
        (target / 'a.txt').write_text('updated\n', encoding='utf-8')

        continued = ws.prepare(legacy_task)
        self.assertEqual(continued['workspace_isolation'], 'worktree')
        arts = ws.artifacts(legacy_task)
        self.assertIn('updated', arts['diff'])
        self.assertEqual(ws.check_ref_integrity(legacy_task)['status'], 'unchanged')
        gitdir, commondir = ws.verify(legacy_task)
        self.assertEqual(str(gitdir), legacy_task['workspace_gitdir'])
        self.assertEqual(str(commondir), legacy_task['workspace_commondir'])

    def test_clone_cleanup_still_raises_not_implemented_in_t2(self):
        ws = Workspaces(self.root / 'data')
        clone_path = str(self.root / 'data' / 'clones' / 'c1')
        with self.assertRaises(HubError) as ctx:
            ws.cleanup({'task_id': 'c1', 'path': clone_path,
                        'cwd': str(self.repo), 'workspace_isolation': 'clone'})
        self.assertEqual(ctx.exception.code, 'ISOLATION_NOT_IMPLEMENTED')
        self.assertIn('clone', str(ctx.exception))

    def test_container_and_unknown_workspace_isolation_fail_closed(self):
        ws = Workspaces(self.root / 'data')
        with self.assertRaises(HubError) as ctx:
            ws.backend_for({'workspace_isolation': 'container'})
        self.assertEqual(ctx.exception.code, 'ISOLATION_NOT_IMPLEMENTED')

        for bad in ('unknown', '', 42):
            with self.subTest(bad=bad):
                with self.assertRaises(HubError) as err:
                    ws.backend_for({'workspace_isolation': bad})
                self.assertEqual(err.exception.code, 'INVALID_WORKSPACE')

    def test_dispatch_uses_task_record_not_global_config(self):
        calls = []

        class StubCloneBackend(IsolationBackend):
            name = 'clone'

            def prepare(self, task):
                calls.append(('prepare', task['id']))
                return {'workspace': str(self.data_dir / 'clones' / task['id']), 'workspace_isolation': 'clone'}

            def artifacts(self, task):
                calls.append(('artifacts', task['id']))
                return {'workspace': task['workspace']}

            def verify(self, workspace, *, expected_gitdir=None, expected_commondir=None, task=None):
                calls.append(('verify', workspace))
                return (workspace, None)

            def check_ref_integrity(self, task):
                calls.append(('check_ref_integrity', task['id']))
                return {'status': 'unchanged', 'changed': [], 'merge_blocked': False}

            def cleanup(self, item):
                calls.append(('cleanup', item['task_id']))
                return None

        ws = Workspaces(self.root / 'data', backends={'worktree': WorktreeBackend, 'clone': StubCloneBackend})
        prepared = ws.prepare({'id': 'stub1', 'cwd': str(self.repo), 'mode': 'edit_worktree', 'workspace_isolation': 'clone'})
        self.assertEqual(prepared['workspace_isolation'], 'clone')
        ws.artifacts(dict(prepared, id='stub1', mode='edit_worktree'))
        ws.verify(dict(prepared, id='stub1'))
        ws.check_ref_integrity(dict(prepared, id='stub1', mode='edit_worktree'))
        ws.cleanup({'task_id': 'stub1', 'workspace_isolation': 'clone'})
        self.assertEqual(
            [name for name, _ in calls],
            ['prepare', 'artifacts', 'verify', 'check_ref_integrity', 'cleanup'],
        )

    def test_worktree_backend_cleanup_removes_clean_worktree_and_rejects_symlink(self):
        ws = Workspaces(self.root / 'data')
        prepared = ws.prepare({'id': 'clean-1', 'cwd': str(self.repo), 'mode': 'edit_worktree'})
        item = {
            'task_id': 'clean-1',
            'path': prepared['workspace'],
            'cwd': str(self.repo),
            'expected_gitdir': prepared['workspace_gitdir'],
            'expected_commondir': prepared['workspace_commondir'],
            'workspace_branch': prepared['workspace_branch'],
            'workspace_isolation': 'worktree',
        }
        self.assertIsNone(ws.cleanup(item))
        self.assertFalse(Path(prepared['workspace']).exists())

        link = self.root / 'data' / 'worktrees' / 'sym-1'
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(self.repo)
        with self.assertRaises(HubError) as ctx:
            ws.cleanup({'task_id': 'sym-1', 'path': str(link), 'cwd': str(self.repo), 'workspace_isolation': 'worktree'})
        self.assertEqual(ctx.exception.code, 'WORKSPACE_GIT_TAMPERED')


if __name__ == '__main__':
    unittest.main()
