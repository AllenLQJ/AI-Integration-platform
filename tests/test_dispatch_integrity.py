"""Regressions for workspace handoff, dispatch receipts and recovery contracts."""
import hashlib
from concurrent.futures import ThreadPoolExecutor
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_hub.adapters.muse import Muse
from agent_hub.adapters.remote import Remote
from agent_hub.daemon import start_drain
from agent_hub.models import HubError
from agent_hub.service import Service
from agent_hub.work_items import software_dashboard_acceptance
from hub_fixtures import Fake, with_work_item


class Writer(Fake):
    capabilities = ['delegate']

    def run(self, task, cancel, event):
        if task['prompt'] != 'skip':
            (Path(task['workspace']) / 'output.txt').write_text(task['prompt'])
        return {'answer': 'done'}


class DispatchIntegrityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cwd = self.root / 'workspace'
        self.cwd.mkdir()
        self.service = Service(self.root / 'data', {'a': Fake(), 'b': Fake(), 'writer': Writer()})
        self.addCleanup(self.service.close)
        self.service.max_auto_rework = 0

    def submit(self, key, prompt='task', **extra):
        args = dict(request_id=key, agent='a', cwd=str(self.cwd), mode='read_only', prompt=prompt)
        args.update(extra)
        return self.service.call('submit_task', with_work_item(self.service, args))['id']

    def wait(self, ident):
        for _ in range(300):
            r = self.service.call('get_result', {'task_id': ident})
            if r['ready'] and r['verification']['state'] not in {'awaiting_verification', 'verifying'}:
                self.assertEqual(r['state'], 'succeeded', r)
                return r
            time.sleep(.01)
        self.fail('task did not finish')

    def test_later_writer_cannot_supply_or_overwrite_verification_evidence(self):
        other = self.root / 'independent'
        other.mkdir()
        for text in ('skip', 'original'):
            with self.subTest(text=text):
                (self.cwd / 'output.txt').unlink(missing_ok=True)
                entered, release = threading.Event(), threading.Event()
                original = self.service.verification.run

                def hold(*args, **kwargs):
                    entered.set()
                    if not release.wait(5):
                        raise RuntimeError('timed out waiting for test barrier')
                    return original(*args, **kwargs)

                criteria = [dict(id='output', kind='file_exists', path='output.txt')]
                with patch.object(self.service.verification, 'run', hold):
                    try:
                        first = self.submit('first-' + text, text, agent='writer', mode='delegate',
                                            acceptance=dict(criteria=criteria))
                        self.assertTrue(entered.wait(3))
                        second = self.submit('second-' + text, 'replacement', agent='writer', mode='delegate')
                        # A different directory can make progress during the barrier.
                        self.wait(self.submit('other-' + text, cwd=str(other), agent='writer', mode='delegate'))
                        self.assertEqual(self.service.store.get(second)['state'], 'queued')
                    finally:
                        release.set()
                    check = self.wait(first)['verification']['checks'][0]
                    self.assertEqual(check['outcome'], 'fail' if text == 'skip' else 'pass')
                    if text != 'skip':
                        self.assertEqual(check['evidence']['sha256'], hashlib.sha256(text.encode()).hexdigest())
                    self.wait(second)
                    self.assertEqual((self.cwd / 'output.txt').read_text(), 'replacement')

    def test_manual_recheck_holds_directory_and_rejects_a_busy_writer(self):
        criteria = [dict(id='output', kind='file_exists', path='output.txt')]
        task = self.submit('original', 'original', agent='writer', mode='delegate',
                           acceptance=dict(criteria=criteria))
        self.wait(task)
        s = self.service
        entered, release = threading.Event(), threading.Event()
        check = s.verification.check

        def hold(*args):
            entered.set()
            self.assertTrue(release.wait(5))
            return check(*args)

        with ThreadPoolExecutor(1) as pool, patch.object(s.verification, 'check', hold):
            call = pool.submit(s.call, 'verify_task', dict(task_id=task, request_id='manual'))
            try:
                self.assertTrue(entered.wait(3))
                writer = self.submit('replace', 'new', agent='writer', mode='delegate')
                other = self.root / 'elsewhere'
                other.mkdir()
                self.wait(self.submit('independent', cwd=str(other)))
                self.assertEqual(s.store.get(writer)['state'], 'queued')
            finally:
                release.set()
            self.assertEqual(call.result(timeout=3)['work_status'], 'completed')
        self.wait(writer)
        with s.lock, patch.dict(s.active, {'writer': dict(workspace=str(self.cwd.resolve()), shared=False)}):
            with self.assertRaises(HubError) as err:
                s.call('verify_task', dict(task_id=task, request_id='busy'))
            self.assertEqual(err.exception.code, 'WORKSPACE_BUSY')
            self.assertEqual(s.call('verify_task', dict(task_id=task, request_id='manual')), call.result())

    def test_orphan_verifying_is_retried_after_save_and_recovery_both_failed(self):
        v = self.service.verification
        save = v.save
        failed = threading.Event()

        def once(*args, **kwargs):
            if not failed.is_set():
                failed.set()
                raise OSError('transient storage failure')
            return save(*args, **kwargs)

        with patch.object(v, 'save', once), patch.object(v, 'retry', side_effect=OSError('storage still busy')):
            first = self.submit('first', 'A', agent='writer', mode='delegate', acceptance=dict(
                criteria=[dict(id='output', kind='file_exists', path='output.txt')]))
            self.assertTrue(failed.wait(3))
            second = self.submit('second', 'B', agent='writer', mode='delegate')
            self.assertEqual(self.wait(first)['verification']['checks'][0]['evidence']['sha256'],
                             hashlib.sha256(b'A').hexdigest())
            self.wait(second)

    def test_drain_lock_timeout_does_not_schedule_a_late_stop(self):
        with ThreadPoolExecutor(1) as pool, patch('agent_hub.daemon.DRAIN_LOCK_SECONDS', .05, create=True):
            with self.service.lock:
                future = pool.submit(start_drain, None, self.service, 60)
                with self.assertRaises(HubError) as err:
                    future.result(timeout=1)
                self.assertEqual(err.exception.code, 'DAEMON_BUSY')
            self.assertFalse(self.service.draining.is_set())

    def test_switch_keeps_exact_intent_if_parent_notification_fails(self):
        s = self.service
        root = self.submit('initial', acceptance=software_dashboard_acceptance())
        self.wait(root)
        args = dict(request_id='handoff', task_id=root, agent='b', mode='read_only',
                    prompt='context\n用户本轮指令：\nshort')
        event = s.store.event

        def fail_parent(ident, kind, data):
            if ident == root and kind == 'session':
                raise OSError('interrupted after child creation')
            return event(ident, kind, data)

        with patch.object(s.store, 'event', fail_parent), self.assertRaises(OSError):
            s.call('switch_executor', args)
        child = s.store.by_request('handoff')
        with self.assertRaises(HubError):
            s.call('switch_executor', dict(args, prompt='short'))
        self.assertEqual(s.call('switch_executor', args)['id'], child['id'])

    def test_switch_rejects_submit_and_continue_request_keys(self):
        root = self.submit('initial')
        self.wait(root)
        args = dict(task_id=root, agent='b', mode='read_only', prompt='switch')
        with self.assertRaises(HubError) as err:
            self.service.call('switch_executor', dict(args, request_id='initial'))
        self.assertEqual(err.exception.code, 'REQUEST_CONFLICT')
        self.assertFalse(self.service.store.has_children(root))
        child = self.service.call('continue_task', dict(request_id='continued', task_id=root, prompt='switch'))
        self.wait(child['id'])
        with self.assertRaises(HubError) as err:
            self.service.call('switch_executor', dict(args, request_id='continued', agent='a'))
        self.assertEqual(err.exception.code, 'REQUEST_CONFLICT')

    def test_switch_after_continue_is_a_new_session_and_replays_only_same_request(self):
        root = self.submit('initial')
        self.wait(root)
        child = self.service.call('continue_task', dict(request_id='next', task_id=root, prompt='again'))['id']
        self.wait(child)
        args = dict(request_id='handoff', task_id=child, agent='b', mode='read_only', prompt='check')
        switched = self.service.call('switch_executor', args)
        self.wait(switched['id'])
        self.assertEqual(self.service.call('switch_executor', args), switched)
        member = self.service.work_items.membership(switched['id'])
        self.assertEqual((member['relation'], member['related_task_id']), ('switch', child))
        self.assertNotIn('resume_session', self.service.store.get(switched['id']))
        for change in (dict(agent='a'), dict(task_id=root), dict(prompt='different'), dict(mode='edit_worktree')):
            with self.subTest(change=change), self.assertRaises(HubError) as err:
                self.service.call('switch_executor', dict(args, **change))
            self.assertIn(err.exception.code, {'REQUEST_CONFLICT', 'IDEMPOTENCY_CONFLICT'})
        # Simulate a crash after insertion and before the receipt was filled.
        with self.service.store.connection(write=True) as db:
            db.execute("UPDATE verification_requests SET response=NULL WHERE request_id='handoff'")
        self.assertEqual(self.service.call('switch_executor', args)['id'], switched['id'])

    def test_builtin_remote_recovery_reports_unsupported_without_dispatch(self):
        for name, adapter, baseline in [('ssh', Remote, None), ('muse', Muse, 7)]:
            with self.subTest(name=name), self.service.lock:
                # Real class capability check, no remote transport or credentials.
                self.service.adapters[name] = object.__new__(adapter)
                row = self.service.store.create(name, dict(agent=name, mode='delegate', cwd=str(self.cwd),
                                                prompt='task', session_id='session', baseline=baseline,
                                                delivery='accepted', timeout_seconds=60))
                self.service.store.finish(row['id'], 'interrupted', {})
                with self.assertRaises(HubError) as err:
                    self.service.call('reconcile_task', dict(request_id='recover-' + name, task_id=row['id']))
                self.assertEqual(err.exception.code, 'UNSUPPORTED_MODE')
                self.assertIn('原任务', str(err.exception))
                self.assertEqual(self.service.store.get(row['id'])['state'], 'interrupted')
                self.assertFalse(self.service.store.has_children(row['id']))
