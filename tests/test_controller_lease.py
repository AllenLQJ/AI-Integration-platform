"""Tests for work-item-scoped controller leases, fencing, epoch continuity, and migrations."""
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_hub import mcp_server
from agent_hub.client import WorkItemClient
from agent_hub.models import HubError
from agent_hub.service import Service
from agent_hub.store import Store
from agent_hub.verification import Verification
from hub_fixtures import Fake, ensure_work_item


class ResumableFake(Fake):
    supports_user_resume = True

    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()

    def run(self, task, cancel, on_event):
        self.started.set()
        while not self.release.is_set() and not cancel.is_set():
            time.sleep(0.01)
        return {'answer': 'resumed', 'session_id': 'sess-' + task['id']}


class ControllerLeaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.service = Service(self.root / 'data', {'fake': Fake()})
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self.service.close)

    def _wait_terminal(self, task_id):
        for _ in range(200):
            res = self.service.call('get_result', {'task_id': task_id})
            if res['ready']:
                return res
            time.sleep(0.01)
        self.fail(f'task {task_id} did not finish')

    def _counts(self):
        with self.service.store.connection() as db:
            return (
                db.execute('SELECT count(*) FROM tasks').fetchone()[0],
                db.execute('SELECT count(*) FROM work_item_members').fetchone()[0],
                db.execute('SELECT count(*) FROM events').fetchone()[0],
            )

    def test_claim_by_work_item_id_before_any_task(self):
        wid = ensure_work_item(self.service, 'wi-direct')
        lease = self.service.call('claim_controller', dict(
            request_id='claim-wi-1', task_id=wid, controller_id='ctrl-a'))
        self.assertEqual(lease['work_item_id'], wid)
        self.assertEqual(lease['root_task_id'], wid)
        self.assertEqual(lease['controller_id'], 'ctrl-a')
        self.assertEqual(lease['controller_epoch'], 1)
        # Idempotent replay of claim_controller returns original receipt.
        self.assertEqual(self.service.call('claim_controller', dict(
            request_id='claim-wi-1', task_id=wid, controller_id='ctrl-a')), lease)
        # Second claim increments epoch.
        lease2 = self.service.call('claim_controller', dict(
            request_id='claim-wi-2', task_id=wid, controller_id='ctrl-b'))
        self.assertEqual(lease2['work_item_id'], wid)
        self.assertEqual(lease2['controller_id'], 'ctrl-b')
        self.assertEqual(lease2['controller_epoch'], 2)

    def test_claim_by_member_task_applies_to_work_item(self):
        wid = ensure_work_item(self.service, 'wi-member')
        dev = self.service.call('submit_task', dict(
            request_id='dev-1', agent='fake', prompt='dev', cwd=str(self.root),
            mode='read_only', work_item_id=wid))
        rev = self.service.call('submit_task', dict(
            request_id='rev-1', agent='fake', prompt='rev', cwd=str(self.root),
            mode='read_only', work_item_id=wid, relation='review', related_task_id=dev['id']))
        lease = self.service.call('claim_controller', dict(
            request_id='claim-dev', task_id=dev['id'], controller_id='ctrl-1'))
        self.assertEqual(lease['work_item_id'], wid)
        self.assertEqual(lease['root_task_id'], dev['id'])
        self.assertEqual(lease['controller_epoch'], 1)
        # Claiming via review task lands on the same work item and increments epoch to 2.
        lease2 = self.service.call('claim_controller', dict(
            request_id='claim-rev', task_id=rev['id'], controller_id='ctrl-2'))
        self.assertEqual(lease2['work_item_id'], wid)
        self.assertEqual(lease2['root_task_id'], rev['id'])
        self.assertEqual(lease2['controller_epoch'], 2)
        # get_work_item reflects the work-item lease for both tasks.
        wi_view = self.service.call('get_work_item', {'task_id': dev['id']})
        self.assertEqual(wi_view['controller'], {'controller_id': 'ctrl-2', 'epoch': 2})

    def test_epoch_continuity_above_legacy_root_leases(self):
        wid = ensure_work_item(self.service, 'wi-legacy-epoch')
        t1 = self.service.call('submit_task', dict(
            request_id='leg-1', agent='fake', prompt='p1', cwd=str(self.root),
            mode='read_only', work_item_id=wid))
        t2 = self.service.call('submit_task', dict(
            request_id='leg-2', agent='fake', prompt='p2', cwd=str(self.root),
            mode='read_only', work_item_id=wid))
        # Simulate pre-upgrade per-root leases in controllers table.
        with self.service.store.connection(write=True) as db:
            db.execute('INSERT INTO controllers(root_task_id, controller_id, epoch) VALUES (?,?,?)',
                       (t1['id'], 'old-ctrl', 5))
            db.execute('INSERT INTO controllers(root_task_id, controller_id, epoch) VALUES (?,?,?)',
                       (t2['id'], 'old-ctrl', 9))
        lease = self.service.call('claim_controller', dict(
            request_id='claim-upgrade', task_id=wid, controller_id='old-ctrl'))
        self.assertEqual(lease['work_item_id'], wid)
        self.assertEqual(lease['controller_epoch'], 10)
        # Old controller holding old epoch 9 is rejected as CONTROLLER_STALE.
        with self.assertRaises(HubError) as err:
            self.service.call('submit_task', dict(
                request_id='leg-3', agent='fake', prompt='p3', cwd=str(self.root),
                mode='read_only', work_item_id=wid, controller_id='old-ctrl', controller_epoch=9))
        self.assertEqual(err.exception.code, 'CONTROLLER_STALE')

    def test_submit_task_fencing_replay_conflict_and_no_residue(self):
        wid = ensure_work_item(self.service, 'wi-submit-fence')
        # Unclaimed work item allows submit without lease fields.
        t0 = self.service.call('submit_task', dict(
            request_id='req-0', agent='fake', prompt='before lease', cwd=str(self.root),
            mode='read_only', work_item_id=wid))
        self.assertIn('id', t0)
        self._wait_terminal(t0['id'])

        # Claim work item -> epoch 1, then takeover -> epoch 2.
        l1 = self.service.call('claim_controller', dict(
            request_id='c-1', task_id=wid, controller_id='ctrl-old'))
        l2 = self.service.call('claim_controller', dict(
            request_id='c-2', task_id=wid, controller_id='ctrl-new'))
        self.assertEqual((l1['controller_epoch'], l2['controller_epoch']), (1, 2))

        counts_before = self._counts()
        # Missing, wrong controller_id, old epoch, string epoch, bool epoch all fail closed with no residue.
        bad_leases = [
            {},
            {'controller_id': 'ctrl-old', 'controller_epoch': 1},
            {'controller_id': 'ctrl-new', 'controller_epoch': 1},
            {'controller_id': 'ctrl-old', 'controller_epoch': 2},
            {'controller_id': 'ctrl-new', 'controller_epoch': '2'},
            {'controller_id': 'ctrl-new', 'controller_epoch': True},
            {'controller_id': 123, 'controller_epoch': 2},
        ]
        for idx, bad in enumerate(bad_leases):
            with self.subTest(bad=bad):
                with self.assertRaises(HubError) as err:
                    self.service.call('submit_task', dict(
                        request_id=f'rejected-{idx}', agent='fake', prompt='nope',
                        cwd=str(self.root), mode='read_only', work_item_id=wid, **bad))
                self.assertEqual(err.exception.code, 'CONTROLLER_STALE')
        self.assertEqual(self._counts(), counts_before)

        # Valid lease succeeds.
        t1 = self.service.call('submit_task', dict(
            request_id='req-1', agent='fake', prompt='authorized', cwd=str(self.root),
            mode='read_only', work_item_id=wid,
            controller_id='ctrl-new', controller_epoch=2))
        self.assertIsNotNone(self.service.work_items.membership(t1['id']))

        # Takeover to epoch 3.
        l3 = self.service.call('claim_controller', dict(
            request_id='c-3', task_id=wid, controller_id='ctrl-3'))
        self.assertEqual(l3['controller_epoch'], 3)

        # Same request_id + same content replay succeeds regardless of epoch (old, new, or omitted).
        for replay_lease in ({}, {'controller_id': 'ctrl-old', 'controller_epoch': 1},
                             {'controller_id': 'ctrl-3', 'controller_epoch': 3}):
            replayed = self.service.call('submit_task', dict(
                request_id='req-1', agent='fake', prompt='authorized', cwd=str(self.root),
                mode='read_only', work_item_id=wid, **replay_lease))
            self.assertEqual(replayed['id'], t1['id'])

        # Same request_id + different content still raises REQUEST_CONFLICT.
        with self.assertRaises(HubError) as err:
            self.service.call('submit_task', dict(
                request_id='req-1', agent='fake', prompt='CHANGED', cwd=str(self.root),
                mode='read_only', work_item_id=wid, controller_id='ctrl-old', controller_epoch=1))
        self.assertEqual(err.exception.code, 'REQUEST_CONFLICT')

    def test_unclaimed_work_item_rejects_invalid_lease_types(self):
        wid = ensure_work_item(self.service, 'wi-unclaimed-types')
        for bad in ({'controller_epoch': '1'}, {'controller_epoch': True}, {'controller_id': 99}):
            with self.subTest(bad=bad):
                with self.assertRaises(HubError) as err:
                    self.service.call('submit_task', dict(
                        request_id='bad-type-' + str(bad), agent='fake', prompt='p',
                        cwd=str(self.root), mode='read_only', work_item_id=wid, **bad))
                self.assertEqual(err.exception.code, 'INVALID_ARGUMENT')

    def test_member_tasks_fenced_for_activity_cancel_continue(self):
        wid = ensure_work_item(self.service, 'wi-ops')
        lease = self.service.call('claim_controller', dict(
            request_id='claim-ops', task_id=wid, controller_id='boss'))
        dev = self.service.call('submit_task', dict(
            request_id='ops-dev', agent='fake', prompt='dev', cwd=str(self.root),
            mode='read_only', work_item_id=wid,
            controller_id='boss', controller_epoch=lease['controller_epoch']))
        rev = self.service.call('submit_task', dict(
            request_id='ops-rev', agent='fake', prompt='rev', cwd=str(self.root),
            mode='read_only', work_item_id=wid, relation='review', related_task_id=dev['id'],
            controller_id='boss', controller_epoch=lease['controller_epoch']))
        self._wait_terminal(dev['id'])
        self._wait_terminal(rev['id'])

        activity = {'kind': 'system', 'title': 'checkpoint', 'text': 'ok'}
        # Missing/wrong epoch rejected on both dev and rev member tasks.
        for tid in (dev['id'], rev['id']):
            with self.assertRaises(HubError) as err:
                self.service.call('record_activity', dict(
                    request_id='act-bad-' + tid, task_id=tid, event_id='e1', activity=activity))
            self.assertEqual(err.exception.code, 'CONTROLLER_STALE')
            with self.assertRaises(HubError) as err:
                self.service.call('cancel_task', dict(task_id=tid, controller_id='boss', controller_epoch=99))
            self.assertEqual(err.exception.code, 'CONTROLLER_STALE')
            with self.assertRaises(HubError) as err:
                self.service.call('continue_task', dict(
                    request_id='cont-bad-' + tid, task_id=tid, prompt='more',
                    controller_id='other', controller_epoch=1))
            self.assertEqual(err.exception.code, 'CONTROLLER_STALE')

        # Valid work-item lease succeeds on member tasks.
        rec = self.service.call('record_activity', dict(
            request_id='act-ok', task_id=rev['id'], event_id='e-ok', activity=activity,
            controller_id='boss', controller_epoch=1))
        self.assertEqual(rec['event_id'], 'e-ok')
        canc = self.service.call('cancel_task', dict(
            task_id=rev['id'], controller_id='boss', controller_epoch=1))
        self.assertEqual(canc['task_id'], rev['id'])
        cont = self.service.call('continue_task', dict(
            request_id='cont-ok', task_id=dev['id'], prompt='follow up',
            controller_id='boss', controller_epoch=1))
        self.assertEqual(cont['parent_id'], dev['id'])

    def test_link_task_checks_target_work_item_lease(self):
        wid = ensure_work_item(self.service, 'wi-link-target')
        lease = self.service.call('claim_controller', dict(
            request_id='claim-target', task_id=wid, controller_id='target-owner'))
        orphan = self.service.store.create('orphan-link', dict(
            agent='fake', prompt='old', cwd=str(self.root), mode='read_only'))
        # Orphan has no lease, but target work item DOES -> missing/wrong lease must fail.
        with self.assertRaises(HubError) as err:
            self.service.call('link_task', dict(
                request_id='link-fail', work_item_id=wid, task_id=orphan['id'], relation='linked'))
        self.assertEqual(err.exception.code, 'CONTROLLER_STALE')
        self.assertIsNone(self.service.work_items.membership(orphan['id']))

        with self.assertRaises(HubError) as err:
            self.service.call('link_task', dict(
                request_id='link-fail-2', work_item_id=wid, task_id=orphan['id'], relation='linked',
                controller_id='target-owner', controller_epoch=999))
        self.assertEqual(err.exception.code, 'CONTROLLER_STALE')
        self.assertIsNone(self.service.work_items.membership(orphan['id']))

        # Matching target lease succeeds.
        linked = self.service.call('link_task', dict(
            request_id='link-ok', work_item_id=wid, task_id=orphan['id'], relation='linked',
            controller_id='target-owner', controller_epoch=lease['controller_epoch']))
        self.assertEqual(linked['work_item_id'], wid)
        self.assertEqual(linked['task_id'], orphan['id'])

    def test_resume_task_fenced_by_work_item_lease(self):
        fake = ResumableFake()
        service = Service(self.root / 'resume-data', {'fake': fake})
        self.addCleanup(service.close)
        self.addCleanup(fake.release.set)
        wid = ensure_work_item(service, 'wi-resume')
        lease = service.call('claim_controller', dict(
            request_id='claim-res', task_id=wid, controller_id='res-ctrl'))
        task = service.call('submit_task', dict(
            request_id='res-task', agent='fake', prompt='wait', cwd=str(self.root),
            mode='read_only', work_item_id=wid,
            controller_id='res-ctrl', controller_epoch=lease['controller_epoch']))
        self.assertTrue(fake.started.wait(3))
        (service.root / 'logs' / task['id']).mkdir(parents=True, exist_ok=True)
        service.store.update(task['id'], state='waiting_for_user', intervention={
            'intervention_id': 'iv-1',
            'wait_deadline': time.time() + 60,
        })
        # Missing or stale lease rejected.
        with self.assertRaises(HubError) as err:
            service.call('resume_task', dict(
                request_id='res-bad-1', task_id=task['id'], intervention_id='iv-1'))
        self.assertEqual(err.exception.code, 'CONTROLLER_STALE')
        with self.assertRaises(HubError) as err:
            service.call('resume_task', dict(
                request_id='res-bad-2', task_id=task['id'], intervention_id='iv-1',
                controller_id='res-ctrl', controller_epoch='1'))
        self.assertEqual(err.exception.code, 'CONTROLLER_STALE')
        # Valid lease succeeds.
        resumed = service.call('resume_task', dict(
            request_id='res-ok', task_id=task['id'], intervention_id='iv-1',
            controller_id='res-ctrl', controller_epoch=1))
        self.assertTrue(resumed['acknowledged'])
        fake.release.set()

    def test_standalone_task_keeps_legacy_root_lease(self):
        orphan = self.service.store.create('standalone-1', dict(
            agent='fake', prompt='legacy', cwd=str(self.root), mode='read_only', timeout_seconds=60))
        lease = self.service.call('claim_controller', dict(
            request_id='claim-standalone', task_id=orphan['id'], controller_id='legacy-ctrl'))
        self.assertEqual(lease['root_task_id'], orphan['id'])
        self.assertIsNone(lease['work_item_id'])
        self.assertEqual(lease['controller_epoch'], 1)
        with self.assertRaises(HubError) as err:
            self.service.call('cancel_task', dict(task_id=orphan['id']))
        self.assertEqual(err.exception.code, 'CONTROLLER_STALE')
        ok = self.service.call('cancel_task', dict(
            task_id=orphan['id'], controller_id='legacy-ctrl', controller_epoch=1))
        self.assertEqual(ok['task_id'], orphan['id'])

    def test_idempotent_migration_on_old_schema_db(self):
        db_path = self.root / 'legacy_schema' / 'tasks.db'
        db_path.parent.mkdir(parents=True, exist_ok=True)
        # Create a minimal old-schema DB without work_item_controllers.
        conn = sqlite3.connect(str(db_path))
        conn.executescript('''
            CREATE TABLE tasks (
                id TEXT PRIMARY KEY, request_id TEXT UNIQUE NOT NULL,
                digest TEXT NOT NULL, state TEXT NOT NULL, data TEXT NOT NULL,
                created REAL NOT NULL, updated REAL NOT NULL);
            CREATE TABLE events (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL,
                kind TEXT NOT NULL, data TEXT NOT NULL, timestamp REAL NOT NULL);
            CREATE TABLE controllers (
                root_task_id TEXT PRIMARY KEY, controller_id TEXT NOT NULL, epoch INTEGER NOT NULL);
            INSERT INTO controllers VALUES ('old-root', 'old-c', 4);
        ''')
        conn.commit()
        conn.close()
        # Running Store + Verification init twice must succeed idempotently and preserve old rows.
        for _ in range(2):
            store = Store(db_path)
            Verification(store, None)
            with store.connection() as db:
                tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                self.assertIn('work_item_controllers', tables)
                row = db.execute('SELECT * FROM controllers WHERE root_task_id=?', ('old-root',)).fetchone()
                self.assertEqual((row['controller_id'], row['epoch']), ('old-c', 4))

    def test_work_item_client_and_mcp_signatures_carry_lease(self):
        wid = ensure_work_item(self.service, 'wi-client')
        lease = self.service.call('claim_controller', dict(
            request_id='claim-client', task_id=wid, controller_id='cli-ctrl'))
        wi_client = WorkItemClient(self.service, wid,
                                   controller_id=lease['controller_id'],
                                   controller_epoch=lease['controller_epoch'])
        t = wi_client.dispatch('cli-req-1', 'fake', 'via client', str(self.root), 'read_only')
        self.assertIn('id', t)
        # MCP submit_task forwards controller_id/controller_epoch.
        with patch.object(mcp_server, 'client', self.service):
            mcp_task = mcp_server.submit_task(
                request_id='mcp-req-1', agent='fake', prompt='via mcp', cwd=str(self.root),
                mode='read_only', work_item_id=wid,
                controller_id=lease['controller_id'], controller_epoch=lease['controller_epoch'])
            self.assertIn('id', mcp_task)
            bad = mcp_server.submit_task(
                request_id='mcp-req-bad', agent='fake', prompt='stale', cwd=str(self.root),
                mode='read_only', work_item_id=wid,
                controller_id=lease['controller_id'], controller_epoch=999)
            self.assertEqual(bad['error']['code'], 'CONTROLLER_STALE')

    def test_concurrent_claim_and_submit_no_toctou_leak(self):
        wid = ensure_work_item(self.service, 'wi-toctou')
        lease1 = self.service.call('claim_controller', dict(
            request_id='toctou-c1', task_id=wid, controller_id='ctrl-1'))
        barrier = threading.Barrier(2)
        results = {}

        def do_claim():
            barrier.wait()
            results['claim'] = self.service.call('claim_controller', dict(
                request_id='toctou-c2', task_id=wid, controller_id='ctrl-2'))

        def do_submit():
            barrier.wait()
            try:
                results['submit'] = self.service.call('submit_task', dict(
                    request_id='toctou-s1', agent='fake', prompt='race', cwd=str(self.root),
                    mode='read_only', work_item_id=wid,
                    controller_id='ctrl-1', controller_epoch=lease1['controller_epoch']))
            except HubError as err:
                results['submit_error'] = err.code

        th1 = threading.Thread(target=do_claim)
        th2 = threading.Thread(target=do_submit)
        th1.start(); th2.start()
        th1.join(5); th2.join(5)
        self.assertEqual(results['claim']['controller_epoch'], 2)
        # Either submit ran strictly before claim (and succeeded + attached) or strictly after (and got CONTROLLER_STALE with no task).
        if 'submit' in results:
            self.assertIsNotNone(self.service.work_items.membership(results['submit']['id']))
        else:
            self.assertEqual(results.get('submit_error'), 'CONTROLLER_STALE')
            self.assertIsNone(self.service.store.by_request('toctou-s1'))


if __name__ == '__main__':
    unittest.main()
