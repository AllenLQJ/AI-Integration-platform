import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_hub.service import Service
from hub_fixtures import git, with_work_item


class Writer:
    """A read-only executor that writes anyway, the way an unsandboxed Codex could."""
    capabilities = ['read_only']
    remote_cancel = True

    def __init__(self, policy=None):
        self.policy = policy or {'enforced_by': 'none', 'enforced': False, 'allows_write': True}
        self.write = None
        self.action = None

    def diagnose(self):
        return {'available': True}

    def permission_policy(self, mode):
        return dict(self.policy)

    def run(self, task, cancel, event):
        if self.write:
            for name, text in self.write.items():
                (Path(task['cwd']) / name).write_text(text)
        if self.action:
            self.action(Path(task['cwd']))
        return {'answer': 'read'}


class ReadonlyWatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name) / 'repo'
        self.repo.mkdir()
        git(self.repo, 'init', '-q')
        (self.repo / 'tracked.txt').write_text('v1\n')
        (self.repo / 'dirty.txt').write_text('v1\n')
        git(self.repo, 'add', '-A')
        git(self.repo, '-c', 'user.email=t@example.invalid', '-c', 'user.name=t', 'commit', '-qm', 'init')
        (self.repo / 'dirty.txt').write_text('local edit\n')  # the user's uncommitted work
        self.writer = Writer()
        self.service = Service(Path(self.tmp.name) / 'data', {'writer': self.writer})
        self.addCleanup(self.service.close)

    def run_task(self, request_id):
        task = self.service.call('submit_task', with_work_item(self.service, dict(
            request_id=request_id, agent='writer', prompt='look', cwd=str(self.repo), mode='read_only')))
        deadline = time.monotonic() + 10
        while self.service.store.get(task['id'])['state'] not in {'succeeded', 'failed'}:
            self.assertLess(time.monotonic(), deadline, 'task did not finish')
            time.sleep(.02)
        return task['id'], self.service.call('get_result', {'task_id': task['id']})

    def test_writes_during_a_read_only_run_are_reported(self):
        time.sleep(.01)  # let a rewrite of dirty.txt get a later mtime
        self.writer.write = {'tracked.txt': 'changed\n', 'dirty.txt': 'overwritten\n', 'new.txt': 'x\n'}
        ident, result = self.run_task('writes')
        changes = result['workspace_modified']
        self.assertEqual(changes['paths'], ['dirty.txt', 'new.txt', 'tracked.txt'])
        self.assertNotIn('head', changes)
        events = self.service.store.events(ident, 0, 200)['events']
        self.assertTrue(any(e['kind'] == 'system' and 'workspace_modified' in e['data'] for e in events))

    def test_a_clean_read_only_run_reports_nothing(self):
        _, result = self.run_task('clean')
        self.assertNotIn('workspace_modified', result)

    def test_enforced_read_only_is_not_snapshotted(self):
        self.writer.policy = {'enforced_by': 'sandbox', 'enforced': True, 'allows_write': False}
        with patch('agent_hub.workspace_integrity.readonly_state') as state:
            _, result = self.run_task('enforced')
        state.assert_not_called()
        self.assertNotIn('workspace_modified', result)

    def test_a_directory_outside_git_is_skipped(self):
        plain = Path(self.tmp.name) / 'plain'
        plain.mkdir()
        self.writer.write = {'out.txt': 'x\n'}
        task = self.service.call('submit_task', with_work_item(self.service, dict(
            request_id='plain', agent='writer', prompt='look', cwd=str(plain), mode='read_only')))
        deadline = time.monotonic() + 10
        while self.service.store.get(task['id'])['state'] != 'succeeded':
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.02)
        self.assertNotIn('workspace_modified', self.service.call('get_result', {'task_id': task['id']}))

    def test_readonly_state_returns_none_outside_git(self):
        from agent_hub.workspaces import readonly_state

        plain = Path(self.tmp.name) / 'plain_direct'
        plain.mkdir()
        self.assertIsNone(readonly_state(plain))

    def test_git_failure_at_start_reports_unverified(self):
        from agent_hub.models import HubError

        with patch('agent_hub.workspaces.git', side_effect=HubError('INVALID_WORKSPACE', 'filter probe failed')), \
             patch('agent_hub.workspace_integrity.readonly_changes', side_effect=AssertionError('must not diff unverified')):
            ident, result = self.run_task('fail-start')
        modified = result['workspace_modified']
        self.assertEqual(modified['status'], 'unverified')
        self.assertIn('filter probe failed', modified['error'])
        self.assertEqual(modified['note'], '无法核实只读任务是否改动了工作目录，请人工核对')
        events = self.service.store.events(ident, 0, 200)['events']
        self.assertTrue(any(
            e['kind'] == 'system'
            and e['data'].get('workspace_modified', {}).get('status') == 'unverified'
            for e in events
        ))

    def test_git_failure_at_end_reports_unverified(self):
        from agent_hub import workspaces
        from agent_hub.models import HubError

        real_git = workspaces.git
        calls = {'count': 0}

        def fail_on_after(cwd, *args, **kwargs):
            calls['count'] += 1
            # First two git() calls happen in before snapshot (status + snapshot_refs).
            if calls['count'] >= 3:
                raise HubError('INVALID_WORKSPACE', 'git failed after run')
            return real_git(cwd, *args, **kwargs)

        with patch('agent_hub.workspaces.git', side_effect=fail_on_after), \
             patch('agent_hub.workspace_integrity.readonly_changes', side_effect=AssertionError('must not diff unverified')):
            ident, result = self.run_task('fail-end')
        modified = result['workspace_modified']
        self.assertEqual(modified['status'], 'unverified')
        self.assertIn('git failed after run', modified['error'])
        self.assertEqual(modified['note'], '无法核实只读任务是否改动了工作目录，请人工核对')
        events = self.service.store.events(ident, 0, 200)['events']
        self.assertTrue(any(
            e['kind'] == 'system'
            and e['data'].get('workspace_modified', {}).get('status') == 'unverified'
            for e in events
        ))

    def test_failure_evidence_keeps_workspace_modified(self):
        # The fallback kept when the result file cannot be written must not drop read-only findings.
        evidence = Service._failure_evidence({
            'error': 'x', 'answer': 'dropped',
            'workspace_modified': {'status': 'unverified', 'error': 'git failed'}})
        self.assertEqual(evidence['workspace_modified'], {'status': 'unverified', 'error': 'git failed'})
        self.assertNotIn('answer', evidence)
        self.assertNotIn('workspace_modified', Service._failure_evidence({'error': 'x', 'workspace_modified': 'bad'}))

    def test_git_dir_gone_at_end_reports_unverified(self):
        self.writer.action = lambda cwd: (cwd / '.git').rename(cwd / '.git-moved')
        with patch('agent_hub.workspace_integrity.readonly_changes', side_effect=AssertionError('must not diff unverified')):
            ident, result = self.run_task('git-gone')
        modified = result['workspace_modified']
        self.assertEqual(modified['status'], 'unverified')
        self.assertIn('.git', modified['error'])
        events = self.service.store.events(ident, 0, 200)['events']
        self.assertTrue(any(
            e['kind'] == 'system'
            and e['data'].get('workspace_modified', {}).get('status') == 'unverified'
            for e in events
        ))


if __name__ == '__main__':
    unittest.main()
