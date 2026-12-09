import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_hub.models import HubError
from agent_hub.service import DIAGNOSTICS_LIMIT, Service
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

    def wait_state(self, ident, wanted):
        for _ in range(150):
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
            release.wait(5)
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
            release.wait(5)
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
        finally:
            release.set()
            thread.join(2)
            if task_id is not None:
                with self.service.lock:
                    self.service.active.pop(task_id, None)

    def test_diagnostics_are_redacted_and_bounded(self):
        current = threading.current_thread()
        blob = 'password=supersecret\n' * 400
        with patch('agent_hub.service.traceback.format_stack', return_value=[blob]):
            text = self.service._thread_diagnostics(current)
        self.assertNotIn('supersecret', text)
        self.assertIn('[REDACTED]', text)
        self.assertLessEqual(len(text), DIAGNOSTICS_LIMIT)

    def _stalled(self, task_id):
        return [event for event in self.service.store.events(task_id)['events'] if event['kind'] == 'stalled']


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
