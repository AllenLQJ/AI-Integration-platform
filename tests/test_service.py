import json
import os
import tempfile
import threading
import time
import types
import unittest
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from unittest.mock import patch
from agent_hub.service import Service
from agent_hub.models import HubError, TERMINAL
from agent_hub.workspaces import Workspaces
from hub_fixtures import Fake, PausedServiceTestCase, count_queued_reads
from hub_fixtures import git as run_git


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='hub 中文 space ')
        self.root = Path(self.tmp.name)
        self.fake = Fake()
        self.service = Service(self.root / 'data', {'fake': self.fake})
    def tearDown(self):
        self.service.close()
        self.tmp.cleanup()
    def submit(self, **kw):
        from hub_fixtures import with_work_item
        args = dict(request_id='a', agent='fake', prompt='hello', cwd=str(self.root), mode='read_only')
        args.update(kw)
        return self.service.call('submit_task', with_work_item(self.service, args))
    def wait(self, ident):
        for _ in range(100):
            task = self.service.call('get_task', {'task_id': ident})
            if task['state'] in {'succeeded', 'cancelled', 'failed', 'timed_out'}:
                return task
            time.sleep(.03)
        self.fail('task did not finish')
    @staticmethod
    def _wait_for(check, timeout=3):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if check():
                return True
            time.sleep(.03)
        return False
    def test_duplicate_and_continue(self):
        task = self.submit()
        self.assertEqual(task['id'], self.submit()['id'])
        self.assertEqual(self.wait(task['id'])['state'], 'succeeded')
        child = self.service.call('continue_task', {'request_id': 'b', 'task_id': task['id'], 'prompt': 'next'})
        self.assertEqual(self.wait(child['id'])['session_id'], 'native-123')
        self.assertEqual(self.fake.calls, 2)
    def test_cancel_and_result(self):
        task = self.submit(prompt='wait')
        time.sleep(.1)
        self.service.call('cancel_task', {'task_id': task['id']})
        self.assertEqual(self.wait(task['id'])['state'], 'cancelled')
        self.assertTrue(self.service.call('get_result', {'task_id': task['id']})['ready'])
    def test_remote_session_cancel_is_pending_until_adapter_confirmation(self):
        self.fake.cancel_scope = 'remote_session'
        started, release = threading.Event(), threading.Event()
        def remote_run(task, cancel, event):
            started.set()
            cancel.wait(3)
            release.wait(3)
            raise HubError('CANCELLED', 'confirmed stopped', {'remote_cancelled':True,
                'interrupt_requested':True,'interrupt_acknowledged':True})
        self.fake.run = remote_run
        task = self.submit()
        self.assertTrue(started.wait(3))
        pending = self.service.call('cancel_task',{'task_id':task['id']})
        self.assertEqual(pending['state'],'cancelling')
        self.assertEqual(pending['cancel_scope'],'remote_session')
        self.assertFalse(pending['remote_cancelled'])
        release.set()
        self.wait(task['id'])
        confirmed = self.service.call('cancel_task',{'task_id':task['id']})
        self.assertTrue(confirmed['remote_cancelled'])
        self.assertEqual(self.fake.calls,0)
    def test_queued_cancellation_does_not_claim_a_remote_request(self):
        self.fake.cancel_scope = 'remote_session'
        self.service.per_agent_concurrency['fake'] = 0
        task = self.submit()
        result = self.service.call('cancel_task',{'task_id':task['id']})
        self.assertEqual(result['cancel_scope'],'not_started')
        self.assertFalse(result['remote_cancelled'])
        self.assertEqual(self.fake.calls,0)
    def test_unconfirmed_remote_cancellation_cannot_continue(self):
        self.fake.cancel_scope='remote_hub_task'
        task=self.submit(prompt='wait')
        for _ in range(100):
            if self.fake.calls:break
            time.sleep(.03)
        self.service.call('cancel_task',{'task_id':task['id']})
        self.wait(task['id'])
        with self.assertRaises(HubError) as error:
            self.service.call('continue_task',dict(task_id=task['id'],request_id='unknown-next',prompt='next'))
        self.assertEqual(error.exception.code,'REMOTE_STATE_UNKNOWN')
    def test_validation(self):
        with self.assertRaises(HubError):
            self.submit(timeout_seconds=1)
        with self.assertRaises(HubError):
            self.submit(agent='missing')
    def test_unexpected_adapter_error_keeps_traceback_and_message(self):
        class Broken(Fake):
            def run(self, task, cancel, event):
                return {'answer': {}}['missing_field_sk-' + 'a' * 20]
        self.service.adapters['broken'] = Broken()
        with self.assertLogs('agent_hub.service', level='ERROR') as logs:
            task = self.submit(agent='broken')
            done = self.wait(task['id'])
        self.assertEqual(done['state'], 'failed')
        result = self.service.call('get_result', {'task_id': task['id']})
        self.assertEqual(result['error_code'], 'EXECUTION_ERROR')
        self.assertIn('KeyError', result['error'])
        self.assertIn('missing_field', result['error'])
        self.assertNotIn('a' * 20, result['error'])  # the message is redacted like any result text
        self.assertIn('Traceback', logs.output[0])
        self.assertIn(task['id'], logs.output[0])

    def test_timeout_and_parallel_followup_rejection(self):
        task = self.submit(prompt='wait', timeout_seconds=10)
        # The execution deadline is fixed once the runner emits its running event; then advance
        # the service clock past it instead of sleeping through the 10 s minimum timeout.
        self.assertTrue(self._wait_for(lambda: any(
            e['kind'] == 'state' and e['data'].get('state') == 'running'
            for e in self.service.store.events(task['id'], 0, 200)['events'])))
        real_time = time.time
        clock = types.SimpleNamespace(**{k: getattr(time, k) for k in ('monotonic', 'sleep', 'perf_counter')},
                                      time=lambda: real_time() + 10.5)
        with patch('agent_hub.service.time', clock):
            self.assertTrue(self._wait_for(lambda: self.service.call(
                'get_task', {'task_id': task['id']})['state'] == 'timed_out', 5))
        parent = self.submit(request_id='parent')
        self.wait(parent['id'])
        child = self.service.call('continue_task', dict(request_id='child', task_id=parent['id'], prompt='wait'))
        duplicate = self.service.call('continue_task', dict(request_id='child', task_id=parent['id'], prompt='wait'))
        self.assertEqual(child['id'], duplicate['id'])
        with self.assertRaises(HubError) as error:
            self.service.call('continue_task', dict(request_id='other', task_id=parent['id'], prompt='wait'))
        self.assertEqual(error.exception.code, 'WORKSPACE_BUSY')
        self.service.call('cancel_task', {'task_id': child['id']})
        self.wait(child['id'])
    def test_cancel_during_result_serialization(self):
        entered, release = threading.Event(), threading.Event()
        original = self.service.store.safe
        def blocked(value):
            # Block only the final result serialization, not the events written before it.
            if isinstance(value, dict) and 'permissions' in value:
                entered.set(); release.wait(5)
            return original(value)
        self.service.store.safe = blocked
        task = self.submit()
        self.assertTrue(entered.wait(3))
        self.service.call('cancel_task', {'task_id': task['id']})
        release.set()
        self.assertEqual(self.wait(task['id'])['state'], 'cancelled')
    def test_interrupted_workspace_cannot_be_resumed(self):
        # The scheduler takes queued tasks under this lock; without it, a task can start running
        # between create and update, finish normally, and leave recover() nothing to interrupt.
        with self.service.lock:
            parent = self.service.store.create('a', dict(agent='fake', prompt='x', cwd=str(self.root),
                workspace=str(self.root), mode='read_only', timeout_seconds=10, session_id='sid'))
            self.service.store.update(parent['id'], state='running')
            self.service.store.recover()
        with self.assertRaises(HubError) as error:
            self.service.call('continue_task', dict(request_id='b', task_id=parent['id'], prompt='next'))
        self.assertEqual(error.exception.code, 'WORKSPACE_UNCERTAIN')

    def test_responses_omit_scope_note_unless_list_agents_verbose(self):
        policy = {'enforced': False, 'allows_write': True, 'os_sandbox': False, 'scope_note': 'long ' * 50}
        self.fake.permission_policy = lambda mode: dict(policy)
        self.fake.diagnose = lambda: {'available': True, 'capabilities': ['read_only'],
                                      'permissions': {'read_only': dict(policy)}}
        compact = self.service.call('list_agents', {})['fake']
        self.assertNotIn('scope_note', compact['permissions']['read_only'])
        self.assertIs(compact['permissions']['read_only']['enforced'], False)
        verbose = self.service.call('list_agents', {'verbose': True})['fake']
        self.assertIn('scope_note', verbose['permissions']['read_only'])
        for bad in ({'verbose': 'yes'}, {'other': 1}):
            with self.subTest(bad=bad), self.assertRaises(HubError):
                self.service.call('list_agents', bad)
        task = self.submit()
        self.assertNotIn('scope_note', task['permissions'])
        self.assertIs(task['permissions']['enforced'], False)
        self.wait(task['id'])
        self.assertNotIn('scope_note', json.dumps(self.service.call('get_task', {'task_id': task['id']}), ensure_ascii=False))
        result = self.service.call('get_result', {'task_id': task['id']})
        self.assertNotIn('scope_note', result['permissions'])
        # Stored record keeps the full policy for audit.
        self.assertIn('scope_note', self.service.store.get(task['id'])['permissions'])

    def test_quarantine_error_names_blockers_and_explicit_clear_releases_workspace(self):
        from agent_hub import quarantine
        with self.service.lock:
            old = self.service.store.create('old', dict(agent='fake', prompt='x', cwd=str(self.root),
                workspace=str(self.root), mode='read_only', timeout_seconds=10))
            self.service.store.update(old['id'], state='running')
            self.service.store.recover()
        with self.assertRaises(HubError) as error:
            self.submit(request_id='new')
        details = error.exception.details
        self.assertEqual(error.exception.code, 'WORKSPACE_UNCERTAIN')
        self.assertEqual([t['task_id'] for t in details['quarantined_tasks']], [old['id']])
        self.assertEqual(details['quarantined_count'], 1)
        self.assertIn('clear-quarantine', details['hint'])
        self.assertIn(old['id'], str(error.exception.payload()))
        # Dry run lists the blocker by path without changing anything.
        dry = quarantine.clear(self.service.store, self.service.root, str(self.root), 'test')
        self.assertEqual((dry['applied'], [t['task_id'] for t in dry['tasks']], dry['cleared']),
                         (False, [old['id']], []))
        self.assertTrue(self.service.store.get(old['id']).get('workspace_quarantined'))
        done = quarantine.clear(self.service.store, self.service.root, old['id'], 'verified', apply_changes=True)
        self.assertEqual(done['cleared'], [old['id']])
        self.assertFalse(self.service.store.get(old['id']).get('workspace_quarantined'))
        self.assertEqual(self.service.store.list_quarantined(), [])
        events = self.service.store.events(old['id'], limit=200)['events']
        self.assertTrue(any(e['kind'] == 'system' and e['data'].get('event') == 'workspace_quarantine_cleared'
                            for e in events))
        task = self.submit(request_id='new2')
        self.assertEqual(self.wait(task['id'])['state'], 'succeeded')

    def test_legacy_clone_record_without_workspace_does_not_break_admission(self):
        from agent_hub import quarantine
        legacy = {'id': 'c' * 32, 'cwd': str(self.root), 'mode': 'edit_worktree', 'workspace_isolation': 'clone'}
        self.assertEqual(quarantine.isolation_workspace(self.service.workspaces, legacy), str(self.root))
        with self.assertRaises(HubError):
            quarantine.isolation_workspace(self.service.workspaces, dict(legacy, workspace_isolation='bogus'))

    def test_controller_label_is_stored_outside_digest_and_inherited(self):
        task = self.submit(request_id='labeled', controller='mini-03')
        self.assertEqual(self.service.store.get(task['id'])['controller'], 'mini-03')
        # Replaying the same request from another session is not a digest conflict.
        self.assertEqual(self.submit(request_id='labeled', controller='mini-01')['id'], task['id'])
        self.assertEqual(self.submit(request_id='labeled')['id'], task['id'])
        self.wait(task['id'])
        child = self.service.call('continue_task', {'request_id': 'labeled-next', 'task_id': task['id'], 'prompt': 'next'})
        self.assertEqual(self.service.store.get(child['id'])['controller'], 'mini-03')
        self.wait(child['id'])
        for bad in ('', 'bad name', 'x' * 65, 7, 'a/b'):
            with self.subTest(bad=bad), self.assertRaises(HubError) as error:
                self.submit(request_id='bad-label', controller=bad)
            self.assertEqual(error.exception.code, 'INVALID_ARGUMENT')

    def test_clear_quarantine_refuses_unfinished_tasks(self):
        with self.service.lock:
            task = self.service.store.create('live', dict(agent='fake', prompt='x', cwd=str(self.root),
                workspace=str(self.root), mode='read_only', timeout_seconds=10))
            self.service.store.update(task['id'], state='running', workspace_quarantined=True)
        with self.assertRaises(HubError) as error:
            self.service.store.clear_workspace_quarantine([task['id']], 'x')
        self.assertEqual(error.exception.code, 'WORKSPACE_BUSY')
        self.assertTrue(self.service.store.get(task['id']).get('workspace_quarantined'))

    def test_recovery_blocks_already_queued_task_in_quarantined_workspace(self):
        with self.service.lock:
            spec = dict(agent='fake', prompt='x', cwd=str(self.root), workspace=str(self.root),
                        mode='read_only', timeout_seconds=30)
            old = self.service.store.create('crashed', spec)
            self.service.store.update(old['id'], state='running')
            queued = self.service.store.create('queued-before-crash', spec)
            self.service.store.recover()
        for _ in range(100):
            task = self.service.store.get(queued['id'])
            if task['state'] == 'interrupted': break
            time.sleep(.03)
        self.assertEqual(task['state'], 'interrupted')
        self.assertTrue(task['workspace_quarantined'])
        self.assertEqual(self.fake.calls, 0)
        other = self.root / 'safe'; other.mkdir()
        safe = self.submit(request_id='unaffected', cwd=str(other))
        self.assertEqual(self.wait(safe['id'])['state'], 'succeeded')

    def test_worktree_and_dirty_rejection(self):
        repo = self.root / '原仓库'
        repo.mkdir()
        run_git(repo, 'init'); run_git(repo, 'config', 'user.name', 'Test'); run_git(repo, 'config', 'user.email', 'test@localhost')
        (repo / 'a.txt').write_text('base')
        run_git(repo, 'add', '.'); run_git(repo, 'commit', '-m', 'base')
        ws = Workspaces(self.root / 'data')
        result = ws.prepare(dict(id='123abc', cwd=str(repo), mode='edit_worktree'))
        (Path(result['workspace']) / 'a.txt').write_text('edited')
        self.assertEqual((repo / 'a.txt').read_text(), 'base')
        self.assertIn('edited', ws.artifacts(dict(result, mode='edit_worktree'))['diff'])
        (repo / 'a.txt').write_text('dirty')
        with self.assertRaises(HubError) as error:
            ws.prepare(dict(id='456def', cwd=str(repo), mode='edit_worktree'))
        self.assertEqual(error.exception.code, 'DIRTY_WORKSPACE')
        # Git worktrees live only inside this disposable test directory.

    def test_untracked_files_are_preserved_and_excluded_from_head_worktree(self):
        repo = self.root / '原仓库'
        repo.mkdir()
        git = partial(run_git, repo)
        git('init'); git('config', 'user.name', 'Test'); git('config', 'user.email', 'test@localhost')
        (repo / 'a.txt').write_text('base')
        git('add', '.'); git('commit', '-m', 'base')
        name = '未跟踪 space.txt'
        (repo / name).write_text('local only', encoding='utf-8')
        before = git('status', '--porcelain', '-z')
        task = self.submit(cwd=str(repo), mode='edit_worktree')
        self.assertEqual(self.wait(task['id'])['state'], 'succeeded')
        result = self.service.call('get_result', {'task_id': task['id']})
        artifacts = result['artifacts']
        self.assertEqual(artifacts['baseline'], git('rev-parse', 'HEAD').decode().strip())
        self.assertEqual(artifacts['excluded_untracked_files'], [name])
        self.assertFalse((Path(artifacts['workspace']) / name).exists())
        self.assertEqual((repo / name).read_text(encoding='utf-8'), 'local only')
        self.assertEqual(git('status', '--porcelain', '-z'), before)
        self.assertEqual(artifacts['diff'], '')
        child = self.service.call('continue_task', dict(request_id='untracked-child', task_id=task['id'], prompt='next'))
        self.assertEqual(self.wait(child['id'])['state'], 'succeeded')
        child_result = self.service.call('get_result', {'task_id': child['id']})
        self.assertEqual(child_result['artifacts']['excluded_untracked_files'], [name])
        self.assertEqual(child_result['artifacts']['workspace'], artifacts['workspace'])
        (repo / 'a.txt').write_text('dirty')
        with self.assertRaises(HubError) as error:
            self.service.workspaces.prepare(dict(id='blocked', cwd=str(repo), mode='edit_worktree'))
        self.assertEqual(error.exception.code, 'DIRTY_WORKSPACE')
        git('add', 'a.txt')
        with self.assertRaises(HubError) as error:
            self.service.workspaces.prepare(dict(id='staged-blocked', cwd=str(repo), mode='edit_worktree'))
        self.assertEqual(error.exception.code, 'DIRTY_WORKSPACE')

    def test_configurable_concurrency_and_workspace_exclusion(self):
        self.service.close()
        self.service = Service(self.root / 'limits', {'fake': self.fake},
                               concurrency=2, per_agent_concurrency={'fake': 2})
        other = self.root / 'other'
        other.mkdir()
        a = self.submit(request_id='limit-a', prompt='wait')
        b = self.submit(request_id='limit-b', prompt='wait', cwd=str(other))
        same = self.submit(request_id='limit-same', prompt='wait')
        deadline = time.time() + 3
        while time.time() < deadline and self.fake.calls < 2:
            time.sleep(.03)
        self.assertEqual(self.fake.calls, 2)
        self.assertEqual(self.service.store.get(same['id'])['state'], 'queued')
        self.assertEqual(len(self.service.active), 2)
        self.service.call('cancel_task', {'task_id': a['id']})
        self.wait(a['id'])
        deadline = time.time() + 3
        while time.time() < deadline and self.fake.calls < 3:
            time.sleep(.03)
        self.assertEqual(self.fake.calls, 3)
        for task in (b, same):
            self.service.call('cancel_task', {'task_id': task['id']})

    def test_invalid_concurrency_config(self):
        from agent_hub.config import scheduler_options
        path = self.root / 'config.json'
        path.write_text('{"concurrency":{"global":0}}', encoding='utf-8')
        with self.assertRaises(HubError) as error:
            scheduler_options(self.root)
        self.assertEqual(error.exception.code, 'INVALID_CONFIG')

    def test_failed_edit_preserves_partial_diff_and_logs(self):
        repo = self.root / 'failed repo'
        repo.mkdir()
        run_git(repo, 'init'); run_git(repo, 'config', 'user.name', 'Test'); run_git(repo, 'config', 'user.email', 'test@localhost')
        (repo / 'a.txt').write_text('base')
        run_git(repo, 'add', '.'); run_git(repo, 'commit', '-m', 'base')
        def fail(task, cancel, event):
            (Path(task['workspace']) / 'a.txt').write_text('partial edit')
            raise HubError('CLI_FAILED', 'executor failed',
                           {'exit_code': 7, 'artifacts': {'logs': {'stderr': 'private-log'}}})
        self.fake.run = fail
        task = self.submit(cwd=str(repo), mode='edit_worktree')
        self.assertEqual(self.wait(task['id'])['state'], 'failed')
        result = self.service.call('get_result', {'task_id': task['id']})
        self.assertEqual(result['exit_code'], 7)
        self.assertEqual(result['artifacts']['logs']['stderr'], 'private-log')
        self.assertIn('partial edit', result['artifacts']['diff'])
        self.assertEqual((repo / 'a.txt').read_text(), 'base')

    def test_dynamic_worktree_is_reserved_for_entire_execution(self):
        self.service.close()
        self.service = Service(self.root / 'dynamic', {'fake': self.fake},
                               concurrency=2, per_agent_concurrency={'fake': 2})
        repo = self.root / 'dynamic repo'
        repo.mkdir()
        run_git(repo, 'init'); run_git(repo, 'config', 'user.name', 'Test'); run_git(repo, 'config', 'user.email', 'test@localhost')
        (repo / 'a.txt').write_text('base')
        run_git(repo, 'add', '.'); run_git(repo, 'commit', '-m', 'base')
        task = self.submit(request_id='dynamic-edit', cwd=str(repo), mode='edit_worktree', prompt='wait')
        deadline = time.time() + 5
        workspace = None
        while time.time() < deadline:
            workspace = self.service.store.get(task['id']).get('workspace')
            if workspace and self.fake.calls:
                break
            time.sleep(.03)
        self.assertTrue(workspace)
        # The cwd guard forbids Hub worktrees as a task cwd, so target the same dynamic worktree
        # the way continuations do: cwd is the real repo, workspace is the occupied worktree.
        reader = self.service.submit('dynamic-read', 'fake', 'wait', str(repo), 'read_only',
                                     workspace=workspace)
        self.assertEqual(self.service.workspaces.planned_workspace(self.service.store.get(reader['id'])),
                         workspace)
        time.sleep(.2)
        self.assertEqual(self.service.store.get(reader['id'])['state'], 'queued')
        self.assertEqual(self.fake.calls, 1)
        self.service.call('cancel_task', {'task_id': task['id']})
        self.wait(task['id'])
        deadline = time.time() + 3
        while time.time() < deadline and self.fake.calls < 2:
            time.sleep(.03)
        self.assertEqual(self.fake.calls, 2)
        self.service.call('cancel_task', {'task_id': reader['id']})


class SlowDiagnose:
    capabilities = ['read_only']
    remote_cancel = False

    def __init__(self, delay, started, released):
        self.delay = delay
        self.started = started
        self.released = released
        self.calls = 0

    def diagnose(self):
        self.calls += 1
        self.started.set()
        self.released.wait(timeout=5)
        time.sleep(self.delay)
        return {'available': True, 'capabilities': list(self.capabilities)}

    def permission_policy(self, mode):
        return {'enforced_by': 'test', 'enforced': True, 'allows_write': False}

    def run(self, task, cancel, event):
        return {'answer': 'ok'}


class FastFake:
    capabilities = ['read_only']
    remote_cancel = False
    calls = 0

    def diagnose(self):
        return {'available': True}

    def permission_policy(self, mode):
        return {'enforced_by': 'test', 'enforced': True, 'allows_write': False}

    def run(self, task, cancel, event):
        self.calls += 1
        return {'answer': 'ok'}


class ListAgentsLockTests(unittest.TestCase):
    def test_list_agents_diagnose_does_not_block_other_calls(self):
        root = Path(tempfile.mkdtemp())
        started = threading.Event()
        released = threading.Event()
        slow = SlowDiagnose(0.01, started, released)
        fast = FastFake()
        service = Service(root / "data", {"slow": slow, "fast": fast}, concurrency=1)
        try:
            task = service.store.create(
                "probe",
                dict(agent="fast", prompt="x", cwd=str(root), mode="read_only", timeout_seconds=10),
            )
            results = {}

            def list_agents():
                results["agents"] = service.call("list_agents", {})

            def get_task_while_diagnose_runs():
                started.wait(timeout=5)
                begin = time.monotonic()
                results["task"] = service.call("get_task", {"task_id": task["id"]})
                results["task_wait"] = time.monotonic() - begin

            with ThreadPoolExecutor(2) as pool:
                first = pool.submit(list_agents)
                second = pool.submit(get_task_while_diagnose_runs)
                self.assertTrue(started.wait(timeout=5))
                deadline = time.monotonic() + 2
                while "task" not in results and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertIn("task", results)
                self.assertLess(results["task_wait"], 0.5)
                released.set()
                first.result(timeout=5)
                second.result(timeout=5)
            self.assertIn("slow", results["agents"])
            self.assertTrue(results["agents"]["slow"]["available"])
            self.assertEqual(results["task"]["id"], task["id"])
            self.assertEqual(slow.calls, 1)
        finally:
            service.close()


class StuckFake:
    capabilities = ['read_only']
    remote_cancel = False

    def __init__(self, started, release):
        self.started = started
        self.release = release

    def diagnose(self):
        return {'available': True}

    def permission_policy(self, mode):
        return {'enforced_by': 'test', 'enforced': True, 'allows_write': False}

    def run(self, task, cancel, event):
        self.started.set()
        # Stay running so concurrency stays full until the test releases.
        self.release.wait(timeout=30)
        return {'answer': 'ok'}


class SchedulerWakeupTests(unittest.TestCase):
    def test_idle_scheduler_does_not_scan_the_queue_twenty_times_per_second(self):
        with tempfile.TemporaryDirectory() as td:
            service = Service(Path(td) / 'data', {'fake': Fake()})
            try:
                calls = []
                with count_queued_reads(service.store, calls):
                    time.sleep(1.05)
                self.assertLessEqual(len(calls), 4)
            finally:
                service.close()

    def test_full_slots_skip_queue_reads_and_completion_wakes_a_followup(self):
        started, release, followed = threading.Event(), threading.Event(), threading.Event()
        class Gated(Fake):
            def run(self, task, cancel, event):
                if task['prompt'] == 'first':
                    started.set()
                    release.wait(4)
                else:
                    followed.set()
                return {'answer': 'done'}
        with tempfile.TemporaryDirectory() as td:
            service = Service(Path(td) / 'data', {'fake': Gated()}, concurrency=1)
            try:
                service.submit('first', 'fake', 'first', td, 'read_only')
                self.assertTrue(started.wait(2))
                service.submit('second', 'fake', 'second', td, 'read_only')
                calls = []
                with count_queued_reads(service.store, calls):
                    time.sleep(.25)
                    self.assertEqual(calls, [])
                    release.set()
                    self.assertTrue(followed.wait(.6), 'completion should notify the scheduler without waiting for fallback')
            finally:
                release.set()
                service.close()

    def test_schedule_skips_quarantine_reads_when_idle_or_full(self):
        root = Path(tempfile.mkdtemp())
        started = threading.Event()
        release = threading.Event()
        stuck = StuckFake(started, release)
        service = Service(root / 'data', {'fake': stuck}, concurrency=1)
        try:
            calls = {'n': 0}
            original_q = service.store.list_quarantined

            def counting_q():
                calls['n'] += 1
                return original_q()

            service.store.list_quarantined = counting_q
            before = calls['n']
            deadline = time.monotonic() + 0.5
            while time.monotonic() < deadline:
                self.assertEqual(calls['n'], before, 'list_quarantined called while queue empty')
                time.sleep(0.05)

            # Fill concurrency with a really running worker (not a fake active entry).
            (root / 'b').mkdir(parents=True, exist_ok=True)
            for i in range(3):
                (root / f'q{i}').mkdir(parents=True, exist_ok=True)
            service.store.create(
                'blocker', dict(agent='fake', prompt='x', cwd=str(root / 'b'),
                                mode='read_only', timeout_seconds=30))
            self.assertTrue(started.wait(timeout=5), 'stuck worker did not start')
            for i in range(3):
                service.store.create(
                    f'queued{i}', dict(agent='fake', prompt='x', cwd=str(root / f'q{i}'),
                                       mode='read_only', timeout_seconds=10))
            before = calls['n']
            deadline = time.monotonic() + 0.5
            while time.monotonic() < deadline:
                with service.lock:
                    self.assertGreaterEqual(len(service.active), 1)
                self.assertEqual(calls['n'], before, 'list_quarantined called while concurrency full')
                time.sleep(0.05)

            release.set()
            # Wait until active drains so queued can be considered; quarantine may then be called.
            deadline = time.monotonic() + 3
            while calls['n'] == before and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertGreater(calls['n'], before, 'list_quarantined not called with queued+room')
        finally:
            release.set()
            service.close()


class ScheduleQuarantineTests(unittest.TestCase):
    def test_schedule_does_not_full_scan_per_queued_task(self):
        root = Path(tempfile.mkdtemp())
        fake = FastFake()
        service = Service(root / 'data', {'fake': fake}, concurrency=1)
        try:
            calls = []
            pass_observed = threading.Event()
            original_list = service.store.list
            original_q = service.store.list_quarantined

            def counting_list(states=None):
                calls.append(('list', None if states is None else frozenset(states)))
                return original_list(states)

            def counting_q():
                calls.append(('quarantined', None))
                pass_observed.set()
                return original_q()

            # Seed and instrument atomically: an in-flight pass must not call
            # the original list() and then the newly installed quarantine spy.
            with service.lock:
                q = service.store.create('q0', dict(agent='fake', prompt='x', cwd=str(root),
                                                    mode='read_only', timeout_seconds=10,
                                                    workspace=str(root), workspace_quarantined=True))
                service.store.finish(q['id'], 'interrupted', {'error': 'old'})
                for i in range(5):
                    service.store.create(f'queued{i}', dict(agent='fake', prompt='x', cwd=str(root / 'other'),
                                                            mode='read_only', timeout_seconds=10))
                service.store.list = counting_list
                service.store.list_quarantined = counting_q
            # Direct Store writes use the bounded recovery poll, not a fixed
            # 50ms scheduling cadence. Observe a pass instead of sleeping .2s.
            self.assertTrue(pass_observed.wait(2))
            full_scans = [c for c in calls if c == ('list', None)]
            self.assertEqual(full_scans, [], msg=f'unexpected full-table list calls: {calls}')
            self.assertTrue(any(c[0] == 'quarantined' for c in calls), calls)
            queued_filters = [c for c in calls if c[0] == 'list' and c[1] == frozenset({'queued'})]
            self.assertGreaterEqual(len(queued_filters), 1)
        finally:
            service.close()


class WorkspaceAdmissionTests(unittest.TestCase):
    def test_quarantine_aliases_are_rejected_at_submission(self):
        for kind in (['relative', 'case'] if os.name == 'nt' else ['relative']):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory(prefix='MixedCase-') as td:
                root = Path(td)
                (root / 'alias').mkdir()
                alias = str(root / 'alias' / '..') if kind == 'relative' else str(root).lower()
                service = Service(root / 'data', {'fake': Fake()}, per_agent_concurrency={'fake': 0})
                try:
                    task = service.store.create('old', dict(agent='fake', prompt='old', cwd=td,
                        workspace=alias, workspace_quarantined=True, mode='read_only', timeout_seconds=30))
                    service.store.finish(task['id'], 'interrupted', {})
                    with self.assertRaises(HubError) as error:
                        service.submit('new', 'fake', 'new', td, 'read_only')
                    self.assertEqual(error.exception.code, 'WORKSPACE_UNCERTAIN')
                finally:
                    service.close()


class ResultPublicationTests(unittest.TestCase):
    def test_published_terminal_result_has_already_released_its_slot(self):
        with tempfile.TemporaryDirectory() as td:
            service = Service(Path(td) / 'data', {'fake': Fake()})
            published, release = threading.Event(), threading.Event()
            finish = service._finish_execution

            def pause_after_publication(*args):
                finish(*args)
                published.set()
                release.wait(4)

            try:
                with patch.object(service, '_finish_execution', pause_after_publication):
                    task = service.submit('published', 'fake', 'hello', td, 'read_only')
                    self.assertTrue(published.wait(4))
                    self.assertTrue(service.call('get_result', {'task_id': task['id']})['ready'])
                    self.assertNotIn(task['id'], service.active)
            finally:
                release.set()
                service.close()

    def test_postprocessing_failure_preserves_remote_uncertainty_and_blocks_resume(self):
        class RemoteUnknown(Fake):
            cancel_scope = 'remote_session'

            def run(self, task, cancel, event):
                raise HubError('REMOTE_STATE_UNKNOWN', 'remote outcome unknown', {'remote_cancelled': False})

        with tempfile.TemporaryDirectory() as td:
            service = Service(Path(td) / 'data', {'fake': RemoteUnknown()}, per_agent_concurrency={'fake': 0})
            try:
                task = service.submit('unknown', 'fake', 'work', td, 'edit_worktree')
                service.store.update(task['id'], state='running', workspace=td, session_id='existing-session')
                task = service.store.get(task['id'])
                with self.assertLogs('agent_hub.service', level='ERROR'), patch.object(
                        service, 'permissions', side_effect=OSError('synthetic postprocessing failure')):
                    service.execute(task, threading.Event())
                final = service.store.get(task['id'])
                self.assertEqual(final['state'], 'interrupted')
                self.assertTrue(final.get('workspace_quarantined'))
                result = service.call('get_result', {'task_id': task['id']})
                self.assertFalse(result['remote_cancelled'])
                self.assertEqual(result['error_code'], 'REMOTE_STATE_UNKNOWN')
                with self.assertRaises(HubError):
                    service.call('continue_task', dict(request_id='unsafe-resume', task_id=task['id'], prompt='next'))
            finally:
                service.close()

    def test_write_and_replace_failures_release_slot_and_allow_followup(self):
        for failure in ('write', 'replace'):
            with self.subTest(failure=failure), tempfile.TemporaryDirectory() as td:
                service = Service(Path(td) / 'data', {'fake': Fake()}, concurrency=1)
                self.addCleanup(service.close)
                original_write, original_replace = Path.write_text, __import__('os').replace

                def write(path, *args, **kwargs):
                    if path.parent.name == 'results':
                        raise OSError('synthetic full disk')
                    return original_write(path, *args, **kwargs)

                def replace(source, target):
                    if Path(target).parent.name == 'results':
                        raise OSError('synthetic replace failure')
                    return original_replace(source, target)

                target, replacement = ('pathlib.Path.write_text', write) if failure == 'write' else ('os.replace', replace)
                try:
                    with patch(target, replacement), patch.object(threading, 'excepthook'):
                        first = service.submit('first', 'fake', 'hello', td, 'read_only')
                        deadline = time.monotonic() + 4
                        while time.monotonic() < deadline:
                            current = service.store.get(first['id'])
                            if current['state'] == 'failed' and first['id'] not in service.active:
                                break
                            time.sleep(.02)
                        self.assertEqual(current['state'], 'failed')
                        self.assertNotIn(first['id'], service.active)
                        result = service.call('get_result', {'task_id': first['id']})
                        self.assertEqual(result['error_code'], 'RESULT_PERSISTENCE_ERROR')
                        self.assertNotIn('path', current['result'])
                    second = service.submit('second', 'fake', 'next', td, 'read_only')
                    deadline = time.monotonic() + 4
                    while time.monotonic() < deadline:
                        following = service.store.get(second['id'])
                        if following['state'] == 'succeeded':
                            break
                        time.sleep(.02)
                    self.assertEqual(following['state'], 'succeeded')
                    self.assertEqual(list((service.root / 'results').glob('*.tmp')), [])
                finally:
                    service.close()


class WorkspaceQuarantineTests(PausedServiceTestCase):
    def test_unknown_remote_workspace_blocks_queued_and_new_tasks(self):
        class Unknown(Fake):
            cancel_scope = 'remote_session'

            def run(self, task, cancel, event):
                raise HubError('REMOTE_STATE_UNKNOWN', 'synthetic unknown', {'remote_cancelled': False})

        self.service.adapters['fake'] = Unknown()
        first = self.task('first')
        queued = self.task('queued')
        self.service.store.update(first['id'], state='running')
        self.service.execute(first, threading.Event())
        self.assertTrue(self.service.store.get(first['id']).get('workspace_quarantined'))
        with self.assertRaises(HubError) as error:
            self.task('new')
        self.assertEqual(error.exception.code, 'WORKSPACE_UNCERTAIN')
        self.service.per_agent_concurrency['fake'] = 1
        end = time.monotonic() + 3
        while time.monotonic() < end:
            result = self.service.store.get(queued['id'])
            if result['state'] in TERMINAL:
                break
            time.sleep(.02)
        self.assertEqual(result['state'], 'interrupted')
        self.assertEqual(result['result']['error_code'], 'WORKSPACE_UNCERTAIN')

    def test_confirmed_remote_stop_does_not_quarantine(self):
        task = self.task('confirmed')
        self.service.adapters['fake'].cancel_scope = 'remote_session'
        self.service._finish_execution(task, 'cancelled', {'remote_cancelled': True}, threading.Event())
        self.assertFalse(self.service.store.get(task['id']).get('workspace_quarantined'))
        self.assertEqual(self.task('new')['state'], 'queued')

    def test_cancellation_before_executor_dispatch_does_not_quarantine(self):
        task = self.task('cancel-before-dispatch')
        task['acceptance'] = {'criteria': [{'id': 'review', 'kind': 'content_review', 'required': True}]}
        self.service.adapters['fake'].cancel_scope = 'remote_session'
        cancel = threading.Event()
        with patch.object(self.service.verification, 'snapshot', side_effect=lambda *_: cancel.set()), \
                patch.object(self.service, '_release_execution_slot',
                             wraps=self.service._release_execution_slot) as release:
            self.service.execute(task, cancel)
        release.assert_called_once_with(task)
        result = self.service.call('get_result', {'task_id': task['id']})
        self.assertEqual(self.service.adapters['fake'].calls, 0)
        self.assertEqual(result['state'], 'cancelled')
        self.assertEqual(result['cancel_scope'], 'not_started')
        self.assertFalse(self.service.store.get(task['id']).get('workspace_quarantined'))
        self.assertEqual(self.task('new')['state'], 'queued')


class ExecutionOutputTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_unconfirmed_local_stopping_blocks_workspace_reuse(self):
        for remote_confirmed in (False, True):
            with self.subTest(remote_confirmed=remote_confirmed):
                class Unconfirmed(Fake):
                    cancel_scope = 'local_process_tree'
                    def run(self, task, cancel, event):
                        raise HubError('PROCESS_STREAM_ERROR','wait timeout', {
                            'local_process_stopped':False,'wait_timeout':True,'remote_cancelled':remote_confirmed})
                service = Service(self.root/('local-unknown-'+str(remote_confirmed)),
                    {'codex':Unconfirmed()},per_agent_concurrency={'codex':0})
                try:
                    task=service.submit('local-unknown','codex','work',str(self.root),'read_only')
                    service.execute(service.store.get(task['id']),threading.Event())
                    result=service.call('get_result',{'task_id':task['id']})
                    self.assertEqual(result['state'],'interrupted')
                    self.assertTrue(result['execution_uncertain'])
                    self.assertEqual(result['remote_cancelled'],remote_confirmed)
                    self.assertTrue(service.store.get(task['id'])['workspace_quarantined'])
                finally:
                    service.close()

    def test_lost_remote_output_does_not_claim_the_remote_execution_failed_or_stopped(self):
        for code in ('PROCESS_STREAM_ERROR', 'OUTPUT_TOO_LARGE'):
            with self.subTest(code=code):
                class RemoteOutputFailure(Fake):
                    cancel_scope = 'remote_session'
                    def run(self, task, cancel, event):
                        raise HubError(code, 'output unavailable', {'local_process_stopped': True})
                service = Service(self.root / code, {'fake': RemoteOutputFailure()}, per_agent_concurrency={'fake': 0})
                try:
                    task = service.submit(code, 'fake', 'work', str(self.root), 'read_only')
                    task = service.store.get(task['id'])
                    service.execute(task, threading.Event())
                    final = service.store.get(task['id'])
                    result = service.call('get_result', {'task_id': task['id']})
                    self.assertEqual(final['state'], 'interrupted')
                    self.assertTrue(final.get('workspace_quarantined'))
                    self.assertFalse(result['remote_cancelled'])
                    self.assertTrue(result['execution_uncertain'])
                    self.assertEqual(result['error_code'], code)
                finally:
                    service.close()

    def test_get_work_item_include_events_and_argument_validation(self):
        class RichFake(Fake):
            def run(self, task, cancel, event):
                event('tool', {'name': 'exec', 'operation': {'command_display': 'echo hi'}})
                event('message', {'message': 'm' * 1500})
                return {'answer': 'ok'}

        service = Service(self.root / 'wi-events', {'fake': RichFake()}, per_agent_concurrency={'fake': 0})
        try:
            from hub_fixtures import with_work_item
            task = service.call('submit_task', with_work_item(
                service, dict(request_id='wi-1', agent='fake', prompt='work', cwd=str(self.root), mode='read_only')))
            service.execute(service.store.get(task['id']), threading.Event())

            # Omitted include_events: full result (backwards-compatible for internal callers).
            default_item = service.call('get_work_item', {'task_id': task['id']})
            default_kinds = [e['kind'] for e in default_item['attempts'][0]['events']]
            self.assertIn('tool', default_kinds)
            self.assertNotIn('events_omitted', default_item['attempts'][0])

            # include_events=True: full result.
            full_item = service.call('get_work_item', {'task_id': task['id'], 'include_events': True})
            self.assertEqual(full_item, default_item)

            # include_events=False: compact result matching MCP default.
            compact_item = service.call('get_work_item', {'task_id': task['id'], 'include_events': False})
            compact_attempt = compact_item['attempts'][0]
            self.assertEqual(compact_attempt['events_omitted'], {'tool': 1})
            self.assertNotIn('tool', [e['kind'] for e in compact_attempt['events']])
            self.assertIn('include_events', compact_item['events_hint'])

            # Non-bool include_events or unknown parameters -> INVALID_ARGUMENT (not TypeError).
            for bad in ({'task_id': task['id'], 'include_events': 'true'},
                        {'task_id': task['id'], 'include_events': 1},
                        {'task_id': task['id'], 'include_events': None},
                        {'task_id': task['id'], 'unknown_arg': 1},
                        {'include_events': False}):
                with self.subTest(bad=bad):
                    with self.assertRaises(HubError) as ctx:
                        service.call('get_work_item', bad)
                    self.assertEqual(ctx.exception.code, 'INVALID_ARGUMENT')
        finally:
            service.close()

    def test_get_events_argument_validation(self):
        from hub_fixtures import with_work_item
        service = Service(self.root / 'ev-val', {'fake': Fake()}, per_agent_concurrency={'fake': 0})
        try:
            task = service.call('submit_task', with_work_item(
                service, dict(request_id='ev-val', agent='fake', prompt='work', cwd=str(self.root), mode='read_only')))
            for bad in ({'task_id': task['id'], 'unknown_arg': 1},
                        {'task_id': task['id'], 'limit': 'bad'},
                        {'task_id': task['id'], 'limit': True},
                        {'task_id': task['id'], 'after_seq': None},
                        {}):
                with self.subTest(bad=bad):
                    with self.assertRaises(HubError) as ctx:
                        service.call('get_events', bad)
                    self.assertEqual(ctx.exception.code, 'INVALID_ARGUMENT')
        finally:
            service.close()

if __name__ == '__main__': unittest.main()
