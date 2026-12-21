"""Characterization of Service.call routing and argument validation.

These pin the observable behaviour (which tool needs which arguments, which error
code comes back) so the dispatcher can be restructured without changing it.
"""
import tempfile
import unittest
from pathlib import Path
from agent_hub.models import HubError
from agent_hub.service import Service
from hub_fixtures import Fake

CONTROLLED = ('continue_task', 'cancel_task', 'verify_task', 'record_verification', 'switch_executor',
              'record_external_verification', 'record_activity', 'link_task', 'reconcile_task', 'claim_controller')


class ServiceDispatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.service = Service(self.root / 'data', {'fake': Fake()})
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.service.close)

    def code(self, tool, arguments):
        with self.assertRaises(HubError) as error:
            self.service.call(tool, arguments)
        return error.exception.code

    def finished(self, request_id='dispatch'):
        from hub_fixtures import with_work_item
        task = self.service.call('submit_task', with_work_item(self.service, dict(
            request_id=request_id, agent='fake', prompt='hi', cwd=str(self.root), mode='read_only')))
        for _ in range(200):
            if self.service.call('get_result', {'task_id': task['id']})['ready']:
                return task['id']
            import time; time.sleep(.02)
        self.fail('task did not finish')

    def test_every_declared_tool_is_routed(self):
        from agent_hub.__main__ import TOOLS
        for tool in TOOLS:
            with self.subTest(tool=tool):
                try:
                    self.service.call(tool, {})
                except HubError as error:
                    self.assertNotEqual(error.code, 'UNKNOWN_TOOL')
                except (TypeError, KeyError):
                    pass  # reached the handler, which wanted arguments

    def test_unknown_tool_is_rejected(self):
        self.assertEqual(self.code('no_such_tool', {}), 'UNKNOWN_TOOL')

    def test_read_only_tools_without_task_arguments(self):
        self.assertEqual(self.service.call('list_agents', {}), {'fake': {'available': True, 'capabilities': Fake.capabilities}})
        self.assertIsInstance(self.service.call('get_capabilities', {}), dict)
        self.assertIsInstance(self.service.call('list_nodes', {}), (dict, list))

    def test_controlled_tools_need_a_task_id_and_reject_internal_fields(self):
        for tool in CONTROLLED:
            with self.subTest(tool=tool, case='missing task_id'):
                self.assertEqual(self.code(tool, {}), 'INVALID_ARGUMENT')
            with self.subTest(tool=tool, case='internal field'):
                self.assertEqual(self.code(tool, {'task_id': 'x', '_internal': 1}), 'INVALID_ARGUMENT')
            with self.subTest(tool=tool, case='unknown task'):
                self.assertEqual(self.code(tool, {'task_id': 'missing', 'request_id': 'r'}), 'TASK_NOT_FOUND')

    def test_per_tool_argument_whitelists(self):
        ident = self.finished()
        cases = {
            'reconcile_task': {'task_id': ident, 'request_id': 'r', 'extra': 1},
            'record_activity': {'task_id': ident, 'request_id': 'r', 'extra': 1},
            'link_task': {'task_id': ident, 'request_id': 'r', 'extra': 1},
            'wait_for_task': {'task_id': ident, 'extra': 1},
            'get_artifact': {'artifact_id': 'a', 'extra': 1},
            'create_work_item': {'request_id': 'r', 'title': 't', 'extra': 1},
            'submit_task': {'request_id': 'r', 'agent': 'fake', 'prompt': 'p', 'cwd': str(self.root),
                            'mode': 'read_only', 'work_item_id': 'w', 'extra': 1},
        }
        for tool, arguments in cases.items():
            with self.subTest(tool=tool):
                self.assertEqual(self.code(tool, arguments), 'INVALID_ARGUMENT')

    def test_wait_for_task_validates_before_waiting(self):
        for arguments in ({}, {'task_id': ''}, {'task_id': 'x', 'after_seq': -1}, {'task_id': 'x', 'timeout_seconds': 11},
                          {'task_id': 'x', 'timeout_seconds': float('nan')}):
            with self.subTest(arguments=arguments):
                self.assertEqual(self.code('wait_for_task', arguments), 'INVALID_ARGUMENT')
        self.assertEqual(self.code('wait_for_task', {'task_id': 'missing', 'timeout_seconds': 0}), 'TASK_NOT_FOUND')

    def test_public_submit_requires_a_work_item(self):
        self.assertEqual(self.code('submit_task', dict(request_id='r', agent='fake', prompt='p',
                                                       cwd=str(self.root), mode='read_only')), 'WORK_ITEM_REQUIRED')

    def test_executors_cannot_record_verification_results(self):
        ident = self.finished()
        for tool in ('record_verification', 'record_external_verification'):
            for verifier in ('fake', 'hub-anything'):
                with self.subTest(tool=tool, verifier=verifier):
                    self.assertEqual(self.code(tool, {'task_id': ident, 'request_id': 'r', 'verifier_id': verifier}),
                                     'INVALID_ARGUMENT')

    def test_task_reads(self):
        ident = self.finished()
        self.assertEqual(self.service.call('get_task', {'task_id': ident})['id'], ident)
        result = self.service.call('get_result', {'task_id': ident})
        self.assertTrue(result['ready'])
        self.assertEqual(self.service.call('get_work_item', {'task_id': ident})['current_task_id'], ident)
        self.assertEqual(self.service.call('get_events', {'task_id': ident})['contract_version'], '1.0')
        for tool in ('get_task', 'get_result', 'get_work_item', 'get_events'):
            with self.subTest(tool=tool):
                self.assertEqual(self.code(tool, {'task_id': 'missing'}), 'TASK_NOT_FOUND')

    def test_cancel_and_continue_route_through_the_controller_path(self):
        ident = self.finished()
        cancelled = self.service.call('cancel_task', {'task_id': ident})
        self.assertEqual((cancelled['task_id'], cancelled['state']), (ident, 'succeeded'))
        child = self.service.call('continue_task', {'request_id': 'c', 'task_id': ident, 'prompt': 'again'})
        self.assertEqual(child['parent_id'], ident)

    def test_activity_is_recorded_and_replayed(self):
        ident = self.finished()
        recorded = self.service.call('record_activity', {'request_id': 'act', 'task_id': ident, 'event_id': 'e1',
                                                         'activity': {'kind': 'message', 'text': 'noted'}})
        self.assertTrue(recorded['ok'])
        self.assertEqual(recorded['event_id'], 'e1')
        self.assertEqual(self.service.call('record_activity', {'request_id': 'act', 'task_id': ident, 'event_id': 'e1',
                                                               'activity': {'kind': 'message', 'text': 'noted'}}), recorded)


class SubmitBaseRefTests(unittest.TestCase):
    def setUp(self):
        from hub_fixtures import git
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-b', 'main')
        git(self.repo, 'config', 'user.email', 'test@example.com')
        git(self.repo, 'config', 'user.name', 'test')
        (self.repo / 'tracked.txt').write_text('base\n', encoding='utf-8')
        git(self.repo, 'add', 'tracked.txt')
        git(self.repo, 'commit', '-m', 'init')
        git(self.repo, 'checkout', '-q', '-b', 'stage/b')
        (self.repo / 'tracked.txt').write_text('base\nstaged\n', encoding='utf-8')
        git(self.repo, 'commit', '-qam', 'staged')
        self.stage = git(self.repo, 'rev-parse', 'HEAD').decode().strip()
        git(self.repo, 'checkout', '-q', 'main')
        self.service = Service(self.root / 'data', {'fake': Fake()})
        self.addCleanup(self.service.close)

    def args(self, request_id, **extra):
        from hub_fixtures import with_work_item
        return with_work_item(self.service, dict(request_id=request_id, agent='fake', prompt='hi',
                                                 cwd=str(self.repo), mode='edit_worktree', **extra))

    def code(self, arguments):
        with self.assertRaises(HubError) as error:
            self.service.call('submit_task', arguments)
        return error.exception.code

    def wait(self, ident):
        import time
        for _ in range(250):
            if self.service.call('get_result', {'task_id': ident})['ready']:
                return self.service.store.get(ident)
            time.sleep(.02)
        self.fail('task did not finish')

    def test_base_ref_only_for_edit_worktree(self):
        arguments = self.args('ro', base_ref='stage/b')
        arguments['mode'] = 'read_only'
        self.assertEqual(self.code(arguments), 'INVALID_ARGUMENT')
        self.assertIsNone(self.service.store.by_request('ro'))

    def test_malformed_base_ref_rejected_at_submit(self):
        for i, bad in enumerate(['', '-x', '--output=/tmp/x', 'a b', 'a..b', 'a~1', 'a^', 'a:b', 'a?', 'a*',
                                 'a[', 'a\\b', 'a\x01', 'main@{1}', 'x' * 201, 7]):
            with self.subTest(base_ref=bad):
                self.assertEqual(self.code(self.args('bad%d' % i, base_ref=bad)), 'INVALID_ARGUMENT')
                self.assertIsNone(self.service.store.by_request('bad%d' % i))

    def test_base_ref_is_part_of_the_idempotency_digest(self):
        first = self.service.call('submit_task', self.args('same', base_ref='stage/b'))
        again = self.service.call('submit_task', self.args('same', base_ref='stage/b'))
        self.assertEqual(first['id'], again['id'])
        self.assertEqual(self.code(self.args('same', base_ref='main')), 'REQUEST_CONFLICT')
        self.assertEqual(self.code(self.args('same')), 'REQUEST_CONFLICT')

    def test_edit_worktree_starts_from_resolved_base_ref(self):
        task = self.wait(self.service.call('submit_task', self.args('ok', base_ref='stage/b'))['id'])
        self.assertEqual(task['state'], 'succeeded')
        self.assertEqual(task['baseline'], self.stage)

    def test_unresolvable_base_ref_fails_task_without_worktree(self):
        task = self.wait(self.service.call('submit_task', self.args('missing', base_ref='stage/missing'))['id'])
        result = self.service.call('get_result', {'task_id': task['id']})
        self.assertEqual(task['state'], 'failed')
        self.assertEqual(result['error_code'], 'INVALID_ARGUMENT')
        self.assertFalse((self.root / 'data' / 'worktrees' / task['id']).exists())

    def test_remote_session_local_executor_accepts_base_ref(self):
        class RemoteSessionLocal(Fake):
            cancel_scope = 'remote_session'
        self.service.adapters['cloud_local'] = RemoteSessionLocal()
        arguments = self.args('remote-session-ok', base_ref='stage/b')
        arguments['agent'] = 'cloud_local'
        task = self.wait(self.service.call('submit_task', arguments)['id'])
        self.assertEqual(task['state'], 'succeeded')
        self.assertEqual(task['baseline'], self.stage)

    def test_remote_node_or_executor_rejects_base_ref(self):
        self.service.nodes.register('far', 'linux', 'far-host', {'fake': ['edit_worktree']}, 'ssh')
        self.assertEqual(self.code(self.args('remote-node', base_ref='stage/b', node_id='far')), 'INVALID_ARGUMENT')
        self.assertIsNone(self.service.store.by_request('remote-node'))

        class RemoteLike(Fake):
            cancel_scope = 'remote_hub_task'
        self.service.adapters['remote'] = RemoteLike()
        arguments = self.args('remote-agent', base_ref='stage/b')
        arguments['agent'] = 'remote'
        self.assertEqual(self.code(arguments), 'INVALID_ARGUMENT')
        self.assertIsNone(self.service.store.by_request('remote-agent'))

    def test_remote_machine_workspace_executor_rejects_base_ref(self):
        from hub_fixtures import git

        class RemoteMachinePlugin(Fake):
            cancel_scope = 'remote_session'

            def permission_policy(self, mode):
                return {'enforced_by': 'plugin', 'enforced': False, 'workspace': 'remote_machine'}

        self.service.adapters['remote_plugin'] = RemoteMachinePlugin()
        arguments = self.args('remote-ws-agent', base_ref='stage/b')
        arguments['agent'] = 'remote_plugin'
        self.assertEqual(self.code(arguments), 'INVALID_ARGUMENT')
        self.assertIsNone(self.service.store.by_request('remote-ws-agent'))
        self.assertEqual(git(self.repo, 'branch', '--list', 'hub/*').strip(), b'')
        worktrees = self.root / 'data' / 'worktrees'
        self.assertFalse(worktrees.exists() and any(worktrees.iterdir()))


if __name__ == '__main__':
    unittest.main()
