import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_hub.models import HubError
from agent_hub.scheduler import DIAGNOSTICS_LIMIT
from agent_hub.service import Service
from agent_hub.store import WORKER_HELD_STATES
from agent_hub.workspaces import workspace_key
from hub_fixtures import Fake, PausedServiceTestCase, with_work_item


class WorkerAbort(SystemExit):
    """BaseException that kills only the worker thread."""


class WatchdogServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.fake = Fake()
        self.service = Service(self.root / 'data', {'fake': self.fake},
                               concurrency=1, per_agent_concurrency={'fake': 1})

    def tearDown(self):
        self.service.close()
        self.tmp.cleanup()

    def submit(self, **kw):
        args = dict(request_id='a', agent='fake', prompt='hello', cwd=str(self.root), mode='read_only')
        args.update(kw)
        return self.service.call('submit_task', with_work_item(self.service, args))

    def wait_state(self, ident, wanted, timeout=20):
        # A deadline, not an iteration count: a loaded runner (or a parallel test
        # run) stretches each pass well beyond 20 ms.
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            task = self.service.store.get(ident)
            if task['state'] in wanted:
                return task
            if task['state'] == 'running' and ident not in self.service.active:
                self.service._dispatch_tasks()
            time.sleep(.02)
        return self.service.store.get(ident)

    def test_baseexception_becomes_execution_lost(self):
        def explode(task, cancel, event):
            raise WorkerAbort(1)
        self.fake.run = explode
        hook = threading.excepthook

        def quiet(args):
            if isinstance(args.exc_value, WorkerAbort):
                return
            hook(args)
        threading.excepthook = quiet
        try:
            task = self.submit()
            current = self.wait_state(task['id'], {'failed'})
            self.assertEqual(current['state'], 'failed')
            self.assertEqual(current['result']['error_code'], 'EXECUTION_LOST')
            self.assertIn('工作区状态不确定', current['result']['error'])
            self.assertTrue(current['workspace_quarantined'])
            self.assertNotIn(task['id'], self.service.active)
            lost = [event for event in self.service.store.events(task['id'])['events']
                    if event['kind'] == 'execution_lost']
            self.assertEqual(len(lost), 1)
            self.assertEqual(lost[0]['data']['diagnostics'], '无活动线程')
            with self.assertRaises(HubError) as error:
                self.service.call('continue_task', {'request_id': 'next', 'task_id': task['id'], 'prompt': 'next'})
            self.assertEqual(error.exception.code, 'WORKSPACE_UNCERTAIN')
            self.fake.run = lambda task, cancel, event: {'answer': task['prompt'], 'session_id': 'native-123'}
            other = self.root / 'other'
            other.mkdir()
            follow = self.submit(request_id='after-lost', cwd=str(other))
            done = self.wait_state(follow['id'], {'succeeded', 'failed'})
            self.assertEqual(done['state'], 'succeeded')
            self.assertNotEqual((done.get('result') or {}).get('error_code'), 'EXECUTION_LOST')
        finally:
            threading.excepthook = hook

    def test_restart_quarantines_planned_worktree_not_source_cwd(self):
        repo = self.root / 'repo'
        repo.mkdir()
        plain = self.root / 'plain'
        plain.mkdir()
        with self.service.lock:
            crashed = self.service.store.create('restart-wt', dict(
                agent='fake', prompt='x', cwd=str(repo), mode='edit_worktree', timeout_seconds=30))
            self.service.store.update(crashed['id'], state='running')
            reader = self.service.store.create('restart-ro', dict(
                agent='fake', prompt='x', cwd=str(plain), mode='read_only', timeout_seconds=30))
            self.service.store.update(reader['id'], state='running')
        data = self.service.root
        self.service.close()
        self.service = Service(data, {'fake': self.fake},
                               concurrency=1, per_agent_concurrency={'fake': 1})
        current = self.service.store.get(crashed['id'])
        planned = self.service.root / 'worktrees' / crashed['id']
        self.assertEqual(current['state'], 'interrupted')
        self.assertTrue(current['workspace_quarantined'])
        self.assertEqual(workspace_key(current['workspace']), workspace_key(planned))
        self.assertNotEqual(workspace_key(current['workspace']), workspace_key(repo))
        recovered = self.service.store.get(reader['id'])
        self.assertEqual(recovered['state'], 'interrupted')
        self.assertTrue(recovered['workspace_quarantined'])
        self.assertFalse(recovered.get('workspace'))
        follow = self.submit(request_id='healthy-same-repo', cwd=str(repo), mode='read_only')
        done = self.wait_state(follow['id'], {'succeeded', 'failed', 'interrupted'})
        self.assertEqual(done['state'], 'succeeded')
        with self.assertRaises(HubError) as error:
            self.submit(request_id='plain-blocked', cwd=str(plain), mode='read_only')
        self.assertEqual(error.exception.code, 'WORKSPACE_UNCERTAIN')

    def test_lost_before_workspace_persist_quarantines_planned_path(self):
        repo = self.root / 'repo'
        repo.mkdir()
        lost = {}
        original_prepare = self.service.workspaces.prepare
        original_update = self.service.store.update

        def prepare(task):
            if task.get('mode') == 'edit_worktree':
                path = self.service.workspaces.planned_workspace(task)
                lost['id'] = task['id']
                lost['path'] = path
                return {'workspace': path, 'baseline': 'b', 'workspace_branch': 'hub/x'}
            return original_prepare(task)

        def update(task_id, **fields):
            if task_id == lost.get('id') and fields.get('workspace') and not fields.get('workspace_quarantined'):
                raise WorkerAbort(1)
            return original_update(task_id, **fields)

        self.service.workspaces.prepare = prepare
        self.service.store.update = update
        hook = threading.excepthook

        def quiet(args):
            if isinstance(args.exc_value, WorkerAbort):
                return
            hook(args)
        threading.excepthook = quiet
        try:
            task = self.submit(request_id='lost-wt', cwd=str(repo), mode='edit_worktree')
            current = self.wait_state(task['id'], {'failed'})
            self.assertEqual(current['state'], 'failed')
            self.assertEqual(current['result']['error_code'], 'EXECUTION_LOST')
            self.assertTrue(current['workspace_quarantined'])
            self.assertEqual(workspace_key(current['workspace']), workspace_key(lost['path']))
            self.assertNotEqual(workspace_key(current['workspace']), workspace_key(repo))
            self.service.workspaces.prepare = original_prepare
            self.service.store.update = original_update
            follow = self.submit(request_id='healthy-same-repo', cwd=str(repo), mode='read_only')
            done = self.wait_state(follow['id'], {'succeeded', 'failed', 'interrupted'})
            self.assertEqual(done['state'], 'succeeded')
        finally:
            threading.excepthook = hook
            self.service.workspaces.prepare = original_prepare
            self.service.store.update = original_update

    def test_successful_task_is_not_lost(self):
        task = self.submit(request_id='ok')
        current = self.wait_state(task['id'], {'succeeded', 'failed'})
        self.assertEqual(current['state'], 'succeeded')
        kinds = {event['kind'] for event in self.service.store.events(task['id'])['events']}
        self.assertNotIn('execution_lost', kinds)
        self.assertNotIn('stalled', kinds)


class WatchdogInjectionTests(PausedServiceTestCase):
    def spec(self, **extra):
        spec = dict(agent='fake', prompt='x', cwd=str(self.root), workspace=str(self.root),
                    mode='delegate', timeout_seconds=1800)
        spec.update(extra)
        return spec

    def test_dead_thread_still_in_active_is_lost(self):
        def done():
            return
        thread = threading.Thread(target=done)
        thread.start()
        thread.join()
        with self.service.lock:
            task = self.service.store.create('dead-active', self.spec())
            self.service.store.update(task['id'], state='running')
            self.service.active[task['id']] = dict(
                agent='fake', workspace=str(self.root), cancel=threading.Event(),
                thread=thread, launched_at=time.monotonic())
            self.service._watch_executions()
            current = self.service.store.get(task['id'])
            self.assertEqual(current['state'], 'failed')
            self.assertEqual(current['result']['error_code'], 'EXECUTION_LOST')
            self.assertTrue(current['workspace_quarantined'])
            self.assertNotIn(task['id'], self.service.active)
            lost = [event for event in self.service.store.events(task['id'])['events']
                    if event['kind'] == 'execution_lost']
            self.assertEqual(lost[0]['data']['diagnostics'], '无活动线程')

    def test_running_grace_and_live_thread_are_not_lost(self):
        release = threading.Event()

        def park():
            release.wait(60)  # Must outlive the test even on a loaded runner; released in finally.
        live = threading.Thread(target=park, daemon=True)
        live.start()
        try:
            with self.service.lock:
                fresh = self.service.store.create('grace', self.spec())
                self.service.store.update(fresh['id'], state='running')
                self.service._watch_executions()
                self.assertEqual(self.service.store.get(fresh['id'])['state'], 'running')
                self.assertFalse(self.service.store.get(fresh['id']).get('workspace_quarantined'))
                worker = threading.Thread(target=lambda: None)
                self.service.active[fresh['id']] = dict(
                    agent='fake', workspace=str(self.root), cancel=threading.Event(),
                    thread=worker, launched_at=time.monotonic())
                self.service._watch_executions()
                self.assertEqual(self.service.store.get(fresh['id'])['state'], 'running')
                self.assertIn(fresh['id'], self.service.active)
                self.service.active.pop(fresh['id'], None)

                running = self.service.store.create('live', self.spec())
                self.service.store.update(running['id'], state='running')
                self.service.active[running['id']] = dict(
                    agent='fake', workspace=str(self.root / 'live'), cancel=threading.Event(),
                    thread=live, launched_at=time.monotonic() - 30)
                for _ in range(5):
                    self.service._watch_executions()
                self.assertEqual(self.service.store.get(running['id'])['state'], 'running')
                self.assertIn(running['id'], self.service.active)
                self.service.active.pop(running['id'], None)

                aged = self.service.store.create('aged', self.spec())
                self.service.store.update(aged['id'], state='running')
                with self.service.store.connection(write=True) as db:
                    db.execute('UPDATE tasks SET updated=? WHERE id=?', (time.time() - 30, aged['id']))
                self.service._watch_executions()
                current = self.service.store.get(aged['id'])
                self.assertEqual(current['state'], 'failed')
                self.assertEqual(current['result']['error_code'], 'EXECUTION_LOST')
        finally:
            release.set()
            live.join(2)

    def test_terminal_task_left_in_active_is_only_cleared(self):
        thread = threading.Thread(target=lambda: None)
        thread.start()
        thread.join()
        with self.service.lock:
            task = self.service.store.create('done', self.spec())
            self.service.store.update(task['id'], state='running')
            self.service.store.finish(task['id'], 'succeeded', {'answer': 'ok'})
            self.service.active[task['id']] = dict(
                agent='fake', workspace=str(self.root), cancel=threading.Event(),
                thread=thread, launched_at=time.monotonic() - 30)
            self.service._watch_launched[task['id']] = time.monotonic() - 30
            self.service._watch_executions()
            current = self.service.store.get(task['id'])
            self.assertEqual(current['state'], 'succeeded')
            self.assertNotIn(task['id'], self.service.active)
            kinds = {event['kind'] for event in self.service.store.events(task['id'])['events']}
            self.assertNotIn('execution_lost', kinds)

    def test_stall_warns_once_per_period_without_changing_state(self):
        release = threading.Event()

        def park():
            release.wait(60)  # Must outlive the test even on a loaded runner; released in finally.
        thread = threading.Thread(target=park, daemon=True)
        thread.start()
        task_id = None
        try:
            with self.service.lock:
                task = self.service.store.create('stall', self.spec())
                task_id = task['id']
                self.service.store.update(task['id'], state='running')
                self.service.active[task['id']] = dict(
                    agent='fake', workspace=str(self.root), cancel=threading.Event(),
                    thread=thread, launched_at=time.monotonic() - 10)
                self.service._watch_executions()
                self.assertEqual(self.service.store.get(task['id'])['state'], 'running')
                self.assertFalse(self._stalled(task['id']))
                old = time.time() - 5000
                with self.service.store.connection(write=True) as db:
                    db.execute('UPDATE events SET timestamp=? WHERE task_id=?', (old, task['id']))
                log = self.service.root / 'logs' / task['id']
                log.mkdir(parents=True)
                stdout = log / 'stdout.log'
                stdout.write_text('quiet', encoding='utf-8')
                self.service._watch_executions()
                self.assertEqual(self.service.store.get(task['id'])['state'], 'running')
                self.assertFalse(self._stalled(task['id']))
                os.utime(stdout, (old, old))
                self.service._watch_executions()
                stalled = self._stalled(task['id'])
                self.assertEqual(len(stalled), 1)
                self.assertEqual(self.service.store.get(task['id'])['state'], 'running')
                self.assertIn(task['id'], self.service.active)
                self.assertNotEqual(stalled[0]['data']['diagnostics'], '无活动线程')
                self.assertLessEqual(len(stalled[0]['data']['diagnostics']), DIAGNOSTICS_LIMIT)
                self.service._watch_executions()
                self.assertEqual(len(self._stalled(task['id'])), 1)
                self.assertEqual(self.service.store.get(task['id'])['state'], 'running')
                # The warning itself is not progress: once the repeat interval passes, the
                # next warning still counts idle time from the last real output.
                self.service._stall_warned_at[task['id']] -= self.service._stall_threshold(task) + 1
                self.service._watch_executions()
                stalled = self._stalled(task['id'])
                self.assertEqual(len(stalled), 2)
                self.assertGreaterEqual(stalled[1]['data']['idle_seconds'], 4999)
        finally:
            release.set()
            thread.join(2)
            if task_id is not None:
                with self.service.lock:
                    self.service.active.pop(task_id, None)

    def test_diagnostics_are_redacted_and_bounded(self):
        current = threading.current_thread()
        blob = 'password=supersecret\n' * 400
        with patch('agent_hub.scheduler.traceback.format_stack', return_value=[blob]):
            text = self.service._thread_diagnostics(current)
        self.assertNotIn('supersecret', text)
        self.assertIn('[REDACTED]', text)
        self.assertLessEqual(len(text), DIAGNOSTICS_LIMIT)

    def _stalled(self, task_id):
        return [event for event in self.service.store.events(task_id)['events'] if event['kind'] == 'stalled']

    def _stop_scheduler(self):
        self.service.stopping.set()
        self.service.scheduler_wakeup.set()
        self.service.thread.join(5)
        self.assertFalse(self.service.thread.is_alive())

    def _allow_dispatch(self):
        self.service.concurrency = 5
        self.service.per_agent_concurrency['fake'] = 5

    def _age(self, task_id, seconds=60):
        with self.service.store.connection(write=True) as db:
            db.execute('UPDATE tasks SET updated=? WHERE id=?', (time.time() - seconds, task_id))

    def _arm_same_workspace_pair(self, lost_request, queued_request):
        self._stop_scheduler()
        self._allow_dispatch()
        started = []
        self.service.adapters['fake'].run = lambda task, cancel, event: started.append(task['id']) or {'answer': 'x'}
        lost = self.service.store.create(lost_request, self.spec())
        self.service.store.update(lost['id'], state='running')
        self._age(lost['id'])
        queued = self.service.store.create(queued_request, self.spec())
        return lost, queued, started

    def test_scan_failure_pauses_dispatch_of_same_workspace(self):
        lost, queued, started = self._arm_same_workspace_pair('lost-scan', 'queued-scan')
        original = self.service.store.list

        def flaky(states=None):
            if states == WORKER_HELD_STATES:
                raise RuntimeError('injected scan failure')
            return original(states)

        with self.assertLogs('agent_hub.scheduler', level='ERROR') as logs:
            with patch.object(self.service.store, 'list', flaky):
                self.service._dispatch_tasks()
        self.assertTrue(any('暂停派发' in line for line in logs.output))
        self.assertEqual(self.service.store.get(lost['id'])['state'], 'running')
        self.assertEqual(self.service.store.get(queued['id'])['state'], 'queued')
        self.assertNotIn(queued['id'], self.service.active)
        self.assertEqual(started, [])
        self.service._dispatch_tasks()
        self.assertEqual(self.service.store.get(lost['id'])['state'], 'failed')
        self.assertEqual(self.service.store.get(lost['id'])['result']['error_code'], 'EXECUTION_LOST')
        self.assertTrue(self.service.store.get(lost['id'])['workspace_quarantined'])
        self.assertNotEqual(self.service.store.get(queued['id'])['state'], 'running')
        self.assertNotIn(queued['id'], self.service.active)
        self.assertEqual(started, [])

    def test_event_failure_still_quarantines_before_same_workspace_starts(self):
        lost, queued, started = self._arm_same_workspace_pair('lost-event', 'queued-event')
        original_event = self.service.store.event

        def event(task_id, kind, data):
            if kind == 'execution_lost':
                self.assertEqual(self.service.store.get(queued['id'])['state'], 'queued')
                self.assertNotIn(queued['id'], self.service.active)
                raise RuntimeError('injected event failure')
            return original_event(task_id, kind, data)

        with patch.object(self.service.store, 'event', event):
            self.service._dispatch_tasks()
        current = self.service.store.get(lost['id'])
        self.assertEqual(current['state'], 'failed')
        self.assertEqual(current['result']['error_code'], 'EXECUTION_LOST')
        self.assertTrue(current['workspace_quarantined'])
        self.assertEqual([item for item in self.service.store.events(lost['id'])['events']
                          if item['kind'] == 'execution_lost'], [])
        self.assertNotEqual(self.service.store.get(queued['id'])['state'], 'running')
        self.assertNotIn(queued['id'], self.service.active)
        self.assertEqual(started, [])

    def test_quarantine_write_failure_holds_workspace_until_persisted(self):
        lost, queued, started = self._arm_same_workspace_pair('lost-q', 'queued-q')
        original_update = self.service.store.update

        def update(task_id, **fields):
            if fields.get('workspace_quarantined'):
                self.assertEqual(self.service.store.get(queued['id'])['state'], 'queued')
                self.assertNotIn(queued['id'], self.service.active)
                raise RuntimeError('injected quarantine failure')
            return original_update(task_id, **fields)

        with patch.object(self.service.store, 'update', update):
            self.service._dispatch_tasks()
            self.assertEqual(self.service.store.get(lost['id'])['state'], 'running')
            self.assertFalse(self.service.store.get(lost['id']).get('workspace_quarantined'))
            self.assertEqual(self.service.store.get(queued['id'])['state'], 'queued')
            self.service._dispatch_tasks()
            self.assertEqual(self.service.store.get(lost['id'])['state'], 'running')
            self.assertEqual(self.service.store.get(queued['id'])['state'], 'queued')
            self.assertEqual(started, [])
        self.service._dispatch_tasks()
        self.assertEqual(self.service.store.get(lost['id'])['state'], 'failed')
        self.assertTrue(self.service.store.get(lost['id'])['workspace_quarantined'])
        self.assertNotEqual(self.service.store.get(queued['id'])['state'], 'running')
        self.assertNotIn(queued['id'], self.service.active)
        self.assertEqual(started, [])

    def test_cancelling_and_waiting_threads_are_reaped_only_when_lost(self):
        release = threading.Event()

        def park():
            release.wait(60)  # Must outlive the test even on a loaded runner; released in finally.
        live = threading.Thread(target=park, daemon=True)
        live.start()
        try:
            with self.service.lock:
                cancelling = self.service.store.create('cancel-lost', self.spec())
                self.service.store.update(cancelling['id'], state='cancelling')
                self._age(cancelling['id'])
                dead = threading.Thread(target=lambda: None)
                dead.start()
                dead.join()
                self.service.active[cancelling['id']] = dict(
                    agent='fake', workspace=str(self.root), cancel=threading.Event(),
                    thread=dead, launched_at=time.monotonic() - 30)
                self.service._watch_executions()
                current = self.service.store.get(cancelling['id'])
                self.assertEqual(current['state'], 'failed')
                self.assertEqual(current['result']['error_code'], 'EXECUTION_LOST')
                self.assertTrue(current['workspace_quarantined'])

                waiting_lost = self.service.store.create('wait-lost', self.spec())
                self.service.store.update(waiting_lost['id'], state='waiting_for_user')
                self._age(waiting_lost['id'])
                self.service._watch_executions()
                current = self.service.store.get(waiting_lost['id'])
                self.assertEqual(current['state'], 'failed')
                self.assertEqual(current['result']['error_code'], 'EXECUTION_LOST')
                self.assertTrue(current['workspace_quarantined'])

                fresh = self.service.store.create('wait-grace', self.spec())
                self.service.store.update(fresh['id'], state='waiting_for_user')
                self.service._watch_executions()
                fresh_now = self.service.store.get(fresh['id'])
                self.assertEqual(fresh_now['state'], 'waiting_for_user')
                self.assertFalse(fresh_now.get('workspace_quarantined'))

                living = self.service.store.create('wait-live', self.spec())
                self.service.store.update(living['id'], state='waiting_for_user')
                self._age(living['id'])
                self.service.active[living['id']] = dict(
                    agent='fake', workspace=str(self.root / 'live-wait'), cancel=threading.Event(),
                    thread=live, launched_at=time.monotonic() - 30)
                self.service._watch_executions()
                self.service._watch_executions()
                current = self.service.store.get(living['id'])
                self.assertEqual(current['state'], 'waiting_for_user')
                self.assertFalse(current.get('workspace_quarantined'))
                kinds = {event['kind'] for event in self.service.store.events(living['id'])['events']}
                self.assertNotIn('execution_lost', kinds)
                self.service.active.pop(living['id'], None)
        finally:
            release.set()
            live.join(2)

    def test_review_parent_is_woken_after_execution_lost_commits(self):
        self._stop_scheduler()
        run = 'rev-lost'
        parent = self.service.store.create('parent-rev', dict(
            agent='fake', prompt='p', cwd=str(self.root), workspace=str(self.root),
            mode='read_only', timeout_seconds=1800,
            acceptance={'criteria': [{'id': 'quality', 'kind': 'content_review', 'description': '必须通过'}],
                        'review': {'agent': 'fake', 'timeout_seconds': 60}}))
        self.service.store.finish(parent['id'], 'succeeded', {'answer': 'ok'})
        reviewer = self.service.store.create('auto-review:' + run, dict(
            agent='fake', prompt='review', cwd=str(self.root), workspace=str(self.root / 'review-ws'),
            mode='text_only', timeout_seconds=60,
            review_of={'task_id': parent['id'], 'review_run_id': run, 'verification_run_id': run}))
        self.service.store.update(reviewer['id'], state='running')
        self._age(reviewer['id'])
        data = {
            'checks': [{'criterion_id': 'quality', 'outcome': 'inconclusive',
                        'reason': '等待审核', 'review_deferred': True}],
            'verification_run_id': run,
            'review': {
                'state': 'running', 'review_run_id': run, 'verification_run_id': run,
                'agent': 'fake', 'timeout_seconds': 60, 'controller_epoch': None,
                'task_id': reviewer['id'],
            },
        }
        with self.service.store.connection(write=True) as db:
            db.execute('INSERT INTO verifications(task_id,state,data) VALUES (?,?,?)',
                       (parent['id'], 'reviewing', json.dumps(data)))
        with self.service.lock:
            self.service.active[reviewer['id']] = dict(
                agent='fake', workspace=str(self.root / 'review-ws'), cancel=threading.Event(),
                thread=threading.Thread(target=lambda: None), launched_at=time.monotonic())
            self.service._release_execution_slot(self.service.store.get(reviewer['id']))
        self.assertNotIn(parent['id'], self.service.review_pending)
        self.assertEqual(self.service.store.get(reviewer['id'])['state'], 'running')
        self.service.review_pending.add(parent['id'])
        saw = threading.Event()
        done = threading.Event()
        original = self.service.store.by_request
        phase = {'arm': True}

        def by_request(request_id):
            task = original(request_id)
            if phase['arm'] and task and task['id'] == reviewer['id'] and task['state'] == 'running':
                phase['arm'] = False
                saw.set()
                self.assertTrue(done.wait(20), 'watchdog did not publish the lost terminal state')
                self.assertEqual(original(request_id)['state'], 'failed')
                return task
            return task

        self.service.store.by_request = by_request
        errors = []

        def run_parent():
            try:
                self.service.verify(parent['id'], review_only=True)
            except Exception as error:
                errors.append(error)

        thread = threading.Thread(target=run_parent)
        thread.start()
        self.assertTrue(saw.wait(20), 'parent review did not observe the running subtask')
        self.assertNotIn(parent['id'], self.service.review_pending)
        with self.service.lock:
            self.service._watch_executions()
        self.assertEqual(self.service.store.get(reviewer['id'])['result']['error_code'], 'EXECUTION_LOST')
        self.assertIn(parent['id'], self.service.review_pending)
        done.set()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        summary = self.service.verification.summary(self.service.store.get(parent['id']), infer=False)
        self.assertEqual(summary['state'], 'reviewing')
        self.assertIn(parent['id'], self.service.review_pending)
        self.service.store.by_request = original
        self.service.verify(parent['id'], review_only=True)
        summary = self.service.verification.summary(self.service.store.get(parent['id']), infer=False)
        self.assertNotEqual(summary['state'], 'reviewing')
        self.assertEqual(summary['review']['state'], 'unavailable')
        self.assertIn('failed', summary['review']['reason'])
        self.assertIn('EXECUTION_LOST', summary['review']['reason'])

    def _reviewing_pair(self, run, *, agent='fake', workspace=None):
        # The pair must stay queued until the test dispatches it: a scheduler pass in
        # between would fail the unavailable reviewer before the parent looks at it.
        self._stop_scheduler()
        directory = workspace or (self.root / ('review-' + run))
        directory.mkdir(parents=True, exist_ok=True)
        parent = self.service.store.create('parent-' + run, dict(
            agent='fake', prompt='p', cwd=str(self.root), workspace=str(self.root),
            mode='read_only', timeout_seconds=1800,
            acceptance={'criteria': [{'id': 'quality', 'kind': 'content_review', 'description': '必须通过'}],
                        'review': {'agent': agent, 'timeout_seconds': 60}}))
        self.service.store.finish(parent['id'], 'succeeded', {'answer': 'ok'})
        reviewer = self.service.store.create('auto-review:' + run, dict(
            agent=agent, prompt='review', cwd=str(directory), workspace=str(directory),
            mode='text_only', timeout_seconds=60,
            review_of={'task_id': parent['id'], 'review_run_id': run, 'verification_run_id': run}))
        data = {
            'checks': [{'criterion_id': 'quality', 'outcome': 'inconclusive',
                        'reason': '等待审核', 'review_deferred': True}],
            'verification_run_id': run,
            'review': {
                'state': 'running', 'review_run_id': run, 'verification_run_id': run,
                'agent': agent, 'timeout_seconds': 60, 'controller_epoch': None,
                'task_id': reviewer['id'],
            },
        }
        with self.service.store.connection(write=True) as db:
            db.execute('INSERT INTO verifications(task_id,state,data) VALUES (?,?,?)',
                       (parent['id'], 'reviewing', json.dumps(data)))
        return parent, reviewer

    def _wake_review_before_dispatch(self, run, parent, reviewer, arm=None, disarm=None):
        """Parent observes the child still queued; dispatch then publishes the terminal state."""
        self._stop_scheduler()
        self.service.review_pending.add(parent['id'])
        saw = threading.Event()
        done = threading.Event()
        original = self.service.store.by_request
        phase = {'arm': True}

        def by_request(request_id):
            task = original(request_id)
            if phase['arm'] and task and task['id'] == reviewer['id'] and task['state'] == 'queued':
                phase['arm'] = False
                saw.set()
                self.assertTrue(done.wait(20), 'dispatch did not finish while review was in flight')
                return task
            return task

        errors = []

        def run_parent():
            try:
                self.service.verify(parent['id'], review_only=True)
            except Exception as error:
                errors.append(error)

        self.service.store.by_request = by_request
        thread = threading.Thread(target=run_parent)
        thread.start()
        try:
            # Generous: a loaded CI runner has taken over 5 s to reach this point.
            self.assertTrue(saw.wait(20), 'parent review did not observe the queued subtask')
            self.assertNotIn(parent['id'], self.service.review_pending)
            if arm is not None:
                arm()
            self.service._dispatch_tasks()
            current = self.service.store.get(reviewer['id'])
            self.assertIn(current['state'], {'failed', 'interrupted'})
            self.assertIn(parent['id'], self.service.review_pending)
        finally:
            if disarm is not None:
                disarm()
            done.set()
            self.service.store.by_request = original
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        summary = self.service.verification.summary(self.service.store.get(parent['id']), infer=False)
        self.assertEqual(summary['state'], 'reviewing')
        self.service.verify(parent['id'], review_only=True)
        summary = self.service.verification.summary(self.service.store.get(parent['id']), infer=False)
        self.assertNotEqual(summary['state'], 'reviewing')
        self.assertEqual(summary['review']['state'], 'unavailable')
        return summary

    def test_review_parent_wakes_when_subtask_fails_before_dispatch(self):
        parent, reviewer = self._reviewing_pair('rev-missing', agent='retired')
        summary = self._wake_review_before_dispatch('rev-missing', parent, reviewer)
        self.assertIn('AGENT_UNAVAILABLE', summary['review']['reason'])
        self.assertEqual(self.service.store.get(reviewer['id'])['result']['error_code'], 'AGENT_UNAVAILABLE')

        parent, reviewer = self._reviewing_pair('rev-uncertain')
        blocked = reviewer['workspace']

        def quarantine():
            holder = self.service.store.create('holder-uncertain', dict(
                agent='fake', prompt='old', cwd=blocked, workspace=blocked,
                mode='read_only', timeout_seconds=30))
            self.service.store.update(holder['id'], workspace_quarantined=True)
            self.service.store.finish(holder['id'], 'interrupted', {'error': 'prior'})

        summary = self._wake_review_before_dispatch('rev-uncertain', parent, reviewer, arm=quarantine)
        self.assertIn('WORKSPACE_UNCERTAIN', summary['review']['reason'])
        self.assertEqual(self.service.store.get(reviewer['id'])['result']['error_code'], 'WORKSPACE_UNCERTAIN')

        parent, reviewer = self._reviewing_pair('rev-planned')
        original = self.service.workspaces.planned_workspace

        def boom(task, isolation=None):
            if task.get('id') == reviewer['id']:
                raise HubError('INVALID_WORKSPACE', '无法计算计划工作区')
            return original(task, isolation=isolation)

        summary = self._wake_review_before_dispatch(
            'rev-planned', parent, reviewer,
            arm=lambda: setattr(self.service.workspaces, 'planned_workspace', boom),
            disarm=lambda: setattr(self.service.workspaces, 'planned_workspace', original))
        self.assertIn('INVALID_WORKSPACE', summary['review']['reason'])
        self.assertEqual(self.service.store.get(reviewer['id'])['result']['error_code'], 'INVALID_WORKSPACE')

    def test_dead_thread_slot_releases_while_quarantine_write_fails(self):
        lost, queued, started = self._arm_same_workspace_pair('lost-slot', 'queued-slot')
        self.service.concurrency = 1
        other_dir = self.root / 'other-ws'
        other_dir.mkdir()
        other = self.service.store.create('other-ws', self.spec(cwd=str(other_dir), workspace=str(other_dir)))
        dead = threading.Thread(target=lambda: None)
        dead.start()
        dead.join()
        self.service.active[lost['id']] = dict(
            agent='fake', workspace=workspace_key(self.root), cancel=threading.Event(),
            thread=dead, launched_at=time.monotonic() - 30)
        original_update = self.service.store.update

        def update(task_id, **fields):
            if fields.get('workspace_quarantined'):
                raise RuntimeError('injected quarantine failure')
            return original_update(task_id, **fields)

        with patch.object(self.service.store, 'update', update):
            with self.assertLogs('agent_hub.scheduler', level='ERROR') as first:
                self.service._dispatch_tasks()
            self.assertEqual(len(first.output), 1)
            self.assertNotIn(lost['id'], self.service.active)
            self.assertEqual(self.service.store.get(lost['id'])['state'], 'running')
            self.assertEqual(self.service.store.get(queued['id'])['state'], 'queued')
            self.assertNotIn(queued['id'], started)
            for _ in range(50):
                if other['id'] in started:
                    break
                time.sleep(.02)
            self.assertIn(other['id'], started)
            lost_events = [item for item in self.service.store.events(lost['id'])['events']
                           if item['kind'] == 'execution_lost']
            self.assertEqual(len(lost_events), 1)
            with self.assertNoLogs('agent_hub.service', level='ERROR'):
                self.service._dispatch_tasks()
                self.service._dispatch_tasks()
            again = [item for item in self.service.store.events(lost['id'])['events']
                     if item['kind'] == 'execution_lost']
            self.assertEqual(len(again), 1)
            self.assertEqual(self.service.store.get(queued['id'])['state'], 'queued')
            self.assertNotIn(queued['id'], started)
            self.assertNotIn(lost['id'], self.service.active)

    def test_diagnostics_keep_innermost_frames_within_utf8_bytes(self):
        current = threading.current_thread()
        outer = 'OUTER-FRAME\n' * 2000
        inner = 'INNER-NECESSARY\n'
        with patch('agent_hub.scheduler.traceback.format_stack', return_value=[outer, inner]):
            text = self.service._thread_diagnostics(current)
        self.assertLessEqual(len(text.encode('utf-8')), DIAGNOSTICS_LIMIT)
        self.assertIn('INNER-NECESSARY', text)
        self.assertNotIn('OUTER-FRAME', text)
        blob = '栈' * 4000
        self.assertGreater(len(blob.encode('utf-8')), DIAGNOSTICS_LIMIT)
        self.assertNotEqual(DIAGNOSTICS_LIMIT % 3, 0)
        with patch('agent_hub.scheduler.traceback.format_stack', return_value=[blob]):
            clipped = self.service._thread_diagnostics(current)
        raw = clipped.encode('utf-8')
        self.assertLessEqual(len(raw), DIAGNOSTICS_LIMIT)
        self.assertEqual(len(raw), DIAGNOSTICS_LIMIT - (DIAGNOSTICS_LIMIT % 3))
        self.assertTrue(clipped.endswith('栈'))


class WatchdogConfigTests(unittest.TestCase):
    def test_invalid_stall_warn_seconds_rejects_startup(self):
        for value in (0, -5, True, '600', float('nan'), float('inf')):
            with self.subTest(value=value):
                tmp = tempfile.TemporaryDirectory()
                self.addCleanup(tmp.cleanup)
                root = Path(tmp.name)
                (root / 'config.json').write_text(json.dumps({
                    'agents': {'fake': {'stall_warn_seconds': value}},
                }), encoding='utf-8')
                with self.assertRaises(HubError) as error:
                    Service(root, {'fake': Fake()})
                self.assertEqual(error.exception.code, 'INVALID_CONFIG')

    def test_executor_override_is_loaded(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / 'config.json').write_text(json.dumps({
            'agents': {'fake': {'stall_warn_seconds': 42.5}},
        }), encoding='utf-8')
        service = Service(root, {'fake': Fake()})
        self.addCleanup(service.close)
        self.assertEqual(service._stall_threshold({'agent': 'fake'}), 42.5)
        self.assertEqual(service.stall_warn_default, 600.0)

    def test_executor_stall_warn_overrides_top_level(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / 'config.json').write_text(json.dumps({
            'stall_warn_seconds': 80,
            'agents': {'fake': {'stall_warn_seconds': 15}},
        }), encoding='utf-8')
        service = Service(root, {'fake': Fake()})
        self.addCleanup(service.close)
        self.assertEqual(service.stall_warn_default, 80.0)
        self.assertEqual(service._stall_threshold({'agent': 'fake'}), 15.0)
        other = tempfile.TemporaryDirectory()
        self.addCleanup(other.cleanup)
        root = Path(other.name)
        (root / 'config.json').write_text(json.dumps({
            'stall_warn_seconds': {'fake': 100, 'other': 7},
            'agents': {'fake': {'stall_warn_seconds': 12.5}},
        }), encoding='utf-8')
        service = Service(root, {'fake': Fake()})
        self.addCleanup(service.close)
        self.assertEqual(service.stall_warn_default, 600.0)
        self.assertEqual(service._stall_threshold({'agent': 'fake'}), 12.5)
        self.assertEqual(service._stall_threshold({'agent': 'other'}), 7.0)
