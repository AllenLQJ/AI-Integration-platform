"""Tests for work-item-scoped controller leases, fencing, epoch continuity, and migrations."""
import asyncio
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from mcp.server.fastmcp.exceptions import ToolError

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
                indexes = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
                self.assertIn('work_item_controllers', tables)
                self.assertIn('tasks_work_item', indexes)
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
        # Dashboards filter by this label, so a dispatch outside MCP gets it from the lease.
        self.assertEqual(self.service.store.get(t['id'])['controller'], 'cli-ctrl')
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

    def test_mcp_boundary_rejects_coerced_controller_epoch_for_all_tools(self):
        wid = ensure_work_item(self.service, 'wi-mcp-strict')
        lease = self.service.call('claim_controller', dict(
            request_id='claim-mcp-strict', task_id=wid, controller_id='ctrl-strict'))
        dev = self.service.call('submit_task', dict(
            request_id='strict-dev', agent='fake', prompt='dev', cwd=str(self.root),
            mode='read_only', work_item_id=wid,
            controller_id='ctrl-strict', controller_epoch=lease['controller_epoch']))
        self._wait_terminal(dev['id'])
        orphan = self.service.store.create('strict-orphan', dict(
            agent='fake', prompt='old', cwd=str(self.root), mode='read_only', timeout_seconds=60))

        tool_payloads = [
            ('submit_task', dict(
                request_id='mcp-s', agent='fake', prompt='p', cwd=str(self.root),
                mode='read_only', work_item_id=wid, controller_id='ctrl-strict')),
            ('continue_task', dict(
                request_id='mcp-c', task_id=dev['id'], prompt='more', controller_id='ctrl-strict')),
            ('cancel_task', dict(task_id=dev['id'], controller_id='ctrl-strict')),
            ('resume_task', dict(
                request_id='mcp-res', task_id=dev['id'], intervention_id='iv-x',
                controller_id='ctrl-strict')),
            ('verify_task', dict(
                request_id='mcp-v', task_id=dev['id'], controller_id='ctrl-strict')),
            ('switch_executor', dict(
                request_id='mcp-sw', task_id=dev['id'], agent='fake', mode='read_only',
                prompt='next', controller_id='ctrl-strict')),
            ('record_activity', dict(
                request_id='mcp-act', task_id=dev['id'], event_id='ev-1',
                activity={'kind': 'system', 'title': 't', 'text': 'ok'},
                controller_id='ctrl-strict')),
            ('link_task', dict(
                request_id='mcp-link', work_item_id=wid, task_id=orphan['id'],
                relation='linked', controller_id='ctrl-strict')),
            ('reconcile_task', dict(
                request_id='mcp-rec', task_id=dev['id'], controller_id='ctrl-strict')),
        ]

        async def run_checks():
            with patch.object(mcp_server, 'client', self.service):
                for tool_name, base_args in tool_payloads:
                    for bad_epoch in (True, '1', 1.0):
                        with self.subTest(tool=tool_name, bad_epoch=bad_epoch):
                            with self.assertRaises(ToolError):
                                await mcp_server.mcp.call_tool(
                                    tool_name, dict(base_args, controller_epoch=bad_epoch))
                # Real int epoch=1 is accepted through FastMCP validation and succeeds.
                ok_act = await mcp_server.mcp.call_tool('record_activity', dict(
                    request_id='mcp-act-ok', task_id=dev['id'], event_id='ev-ok',
                    activity={'kind': 'system', 'title': 't', 'text': 'ok'},
                    controller_id='ctrl-strict', controller_epoch=1))
                self.assertEqual(json.loads(ok_act[0].text)['event_id'], 'ev-ok')
                ok_sub = await mcp_server.mcp.call_tool('submit_task', dict(
                    request_id='mcp-sub-ok', agent='fake', prompt='ok', cwd=str(self.root),
                    mode='read_only', work_item_id=wid,
                    controller_id='ctrl-strict', controller_epoch=1))
                self.assertIn('id', json.loads(ok_sub[0].text))
                # Omitted / None controller_epoch passes FastMCP validation (reaches service layer).
                unclaimed_wid = ensure_work_item(self.service, 'wi-mcp-unclaimed')
                ok_none = await mcp_server.mcp.call_tool('submit_task', dict(
                    request_id='mcp-sub-none', agent='fake', prompt='ok', cwd=str(self.root),
                    mode='read_only', work_item_id=unclaimed_wid))
                self.assertIn('id', json.loads(ok_none[0].text))

        asyncio.run(run_checks())

        # Non-MCP controlled tools (record_verification, record_external_verification) also reject non-int epochs.
        for tool_name, extra in (
            ('record_verification', dict(request_id='rv-bad', task_id=dev['id'], verifier_id='human',
                                         decision='pass', reason='ok')),
            ('record_external_verification', dict(request_id='rev-bad', task_id=dev['id'], verifier_id='ext',
                                                  checks=[])),
        ):
            for bad_epoch in (True, '1', 1.0):
                with self.subTest(tool=tool_name, bad_epoch=bad_epoch):
                    with self.assertRaises(HubError) as err:
                        self.service.call(tool_name, dict(extra, controller_id='ctrl-strict',
                                                          controller_epoch=bad_epoch))
                    self.assertEqual(err.exception.code, 'CONTROLLER_STALE')

    def test_lock_reresolution_when_link_changes_membership_while_waiting(self):
        wid = ensure_work_item(self.service, 'wi-link-race')
        lease = self.service.call('claim_controller', dict(
            request_id='claim-lr', task_id=wid, controller_id='wi-owner'))
        orphan = self.service.store.create('orphan-race', dict(
            agent='fake', prompt='old', cwd=str(self.root), mode='read_only', timeout_seconds=60))
        # Give orphan a legacy root lease so the controlled caller has the OLD root epoch=1.
        old_lease = self.service.call('claim_controller', dict(
            request_id='claim-orphan', task_id=orphan['id'], controller_id='old-owner'))
        self.assertEqual(old_lease['controller_epoch'], 1)
        self.assertIsNone(old_lease['work_item_id'])

        # Force controlled call to resolve lock key ('task:<orphan>') while link_task holds it,
        # block waiting for that lock until link_task finishes linking orphan -> wid, then re-resolve.
        link_holding = threading.Event()
        caller_resolved = threading.Event()
        orig_attach_db = self.service.work_items._attach_db
        orig_lease_lock_keys = self.service.verification.lease_lock_keys
        caller_tid = []
        resolve_calls = [0]

        def wrapped_attach_db(*args, **kwargs):
            link_holding.set()
            caller_resolved.wait(3)
            time.sleep(0.05)  # Let controlled thread enter task_lock('task:<orphan>') and block.
            return orig_attach_db(*args, **kwargs)

        def wrapped_lease_lock_keys(*args, **kwargs):
            keys = orig_lease_lock_keys(*args, **kwargs)
            if caller_tid and threading.get_ident() == caller_tid[0]:
                resolve_calls[0] += 1
                if resolve_calls[0] == 1:
                    self.assertEqual(keys, ('task:' + orphan['id'],))
                    caller_resolved.set()
            return keys

        results = {}

        def run_link():
            # Link orphan into wid using wi-owner's lease? Wait: orphan has old-owner lease,
            # so link_task requires matching BOTH task lease and target work item lease.
            # Set wid's lease to old-owner epoch 2 first? Even cleaner: claim wid with ctrl-w,
            # and keep orphan unclaimed, so controlled call has NO epoch (valid before link, invalid after link).
            results['link'] = self.service.call('link_task', dict(
                request_id='link-race-1', work_item_id=wid, task_id=orphan['id'],
                relation='linked', controller_id='wi-owner', controller_epoch=lease['controller_epoch']))

        # Use an unclaimed orphan so caller's missing/old epoch would have succeeded BEFORE link,
        # and MUST be rejected AFTER link moves it into claimed work item wid.
        with self.service.store.connection(write=True) as db:
            db.execute('DELETE FROM controllers WHERE root_task_id=?', (orphan['id'],))

        def run_controlled():
            caller_tid.append(threading.get_ident())
            link_holding.wait(3)
            try:
                results['activity'] = self.service.call('record_activity', dict(
                    request_id='act-race-1', task_id=orphan['id'], event_id='ev-race',
                    activity={'kind': 'system', 'title': 'stale', 'text': 'must not write'}))
            except HubError as err:
                results['activity_error'] = err.code

        with patch.object(self.service.work_items, '_attach_db', side_effect=wrapped_attach_db), \
             patch.object(self.service.verification, 'lease_lock_keys', side_effect=wrapped_lease_lock_keys):
            t_link = threading.Thread(target=run_link)
            t_ctrl = threading.Thread(target=run_controlled)
            t_link.start(); t_ctrl.start()
            t_link.join(5); t_ctrl.join(5)

        self.assertEqual(results['link']['work_item_id'], wid)
        self.assertEqual(results.get('activity_error'), 'CONTROLLER_STALE')
        self.assertNotIn('activity', results)
        self.assertGreaterEqual(resolve_calls[0], 3)  # Initial resolve -> mismatch re-resolve -> retry resolve -> match.
        # Verify zero activity events were written for orphan.
        events = self.service.store.events(orphan['id'])['events']
        self.assertFalse(any(e['kind'] == 'activity' for e in events))

    def test_claim_takeover_after_check_blocks_stale_write_with_no_residue(self):
        # 1) Single-phase controlled write vs claim_controller on the same work item:
        #    Both share wi:<wid>; if claim_controller enters first, continue_task with old epoch=1
        #    is rejected with CONTROLLER_STALE and leaves zero child tasks; if continue_task enters
        #    first, claim_controller blocks until the write finishes (no check-then-write interleaving).
        wid = ensure_work_item(self.service, 'wi-claim-race')
        l1 = self.service.call('claim_controller', dict(
            request_id='cr-c1', task_id=wid, controller_id='ctrl-1'))
        task = self.service.call('submit_task', dict(
            request_id='cr-t1', agent='fake', prompt='dev', cwd=str(self.root),
            mode='read_only', work_item_id=wid,
            controller_id='ctrl-1', controller_epoch=l1['controller_epoch']))
        self._wait_terminal(task['id'])

        b1 = threading.Barrier(2)
        sp_out = {}

        def sp_claim():
            b1.wait(3)
            sp_out['claim'] = self.service.call('claim_controller', dict(
                request_id='cr-c2', task_id=wid, controller_id='ctrl-2'))

        def sp_continue():
            b1.wait(3)
            try:
                sp_out['child'] = self.service.call('continue_task', dict(
                    request_id='cr-cont-1', task_id=task['id'], prompt='follow-up',
                    controller_id='ctrl-1', controller_epoch=1))
            except HubError as err:
                sp_out['cont_error'] = err.code

        s1, s2 = threading.Thread(target=sp_claim), threading.Thread(target=sp_continue)
        s1.start(); s2.start()
        s1.join(5); s2.join(5)
        self.assertEqual(sp_out['claim']['controller_epoch'], 2)
        if 'child' in sp_out:
            self.assertEqual(self.service.work_items.membership(sp_out['child']['id'])['work_item_id'], wid)
        else:
            self.assertEqual(sp_out.get('cont_error'), 'CONTROLLER_STALE')
            self.assertIsNone(self.service.store.by_request('cr-cont-1'))

        # 2) Two-phase reconcile_task: check_controller passes with epoch 1 in phase 1,
        #    then claim_controller takes over to epoch 2 during remote probe before phase 3 write.
        class ReconcileFake(Fake):
            def __init__(self, barrier):
                super().__init__()
                self.barrier = barrier

            def reconcile(self, t, timeout_seconds=24):
                self.barrier.wait(3)
                time.sleep(0.05)  # Ensure claim_controller completes takeover before phase 3.
                return {
                    'status': 'completed',
                    'answer': 'late-reconciled',
                    'session_id': t.get('session_id'),
                }

        barrier = threading.Barrier(2)
        rec_service = Service(self.root / 'rec-race', {'fake': ReconcileFake(barrier)})
        self.addCleanup(rec_service.close)
        r_wid = ensure_work_item(rec_service, 'wi-rec-race')
        r_l1 = rec_service.call('claim_controller', dict(
            request_id='rc-c1', task_id=r_wid, controller_id='ctrl-1'))
        r_task = rec_service.call('submit_task', dict(
            request_id='rc-t1', agent='fake', prompt='p', cwd=str(self.root),
            mode='read_only', work_item_id=r_wid,
            controller_id='ctrl-1', controller_epoch=r_l1['controller_epoch']))
        # Wait for fake to finish, then set interrupted state with accepted delivery + baseline + session in DB.
        for _ in range(200):
            if rec_service.call('get_result', {'task_id': r_task['id']})['ready']:
                break
            time.sleep(0.01)
        with rec_service.store.connection(write=True) as db:
            row = db.execute('SELECT data FROM tasks WHERE id=?', (r_task['id'],)).fetchone()
            data = json.loads(row['data'])
            data.update(delivery='accepted', baseline=1, session_id='sess-rc')
            db.execute('UPDATE tasks SET state=?, data=? WHERE id=?',
                       ('interrupted', json.dumps(data), r_task['id']))

        out = {}

        def do_reconcile():
            try:
                out['reconcile'] = rec_service.call('reconcile_task', dict(
                    request_id='rc-rec-1', task_id=r_task['id'],
                    controller_id='ctrl-1', controller_epoch=1))
            except HubError as err:
                out['reconcile_error'] = err.code

        def do_takeover():
            barrier.wait(3)
            out['claim'] = rec_service.call('claim_controller', dict(
                request_id='rc-c2', task_id=r_wid, controller_id='ctrl-2'))

        th1 = threading.Thread(target=do_reconcile)
        th2 = threading.Thread(target=do_takeover)
        th1.start(); th2.start()
        th1.join(5); th2.join(5)

        self.assertEqual(out['claim']['controller_epoch'], 2)
        self.assertEqual(out.get('reconcile_error'), 'CONTROLLER_STALE')
        self.assertNotIn('reconcile', out)
        # Task remains interrupted, no reconcile_requests row, no orphan reconciled result file.
        self.assertEqual(rec_service.store.get(r_task['id'])['state'], 'interrupted')
        with rec_service.store.connection() as db:
            self.assertIsNone(db.execute('SELECT * FROM reconcile_requests WHERE request_id=?', ('rc-rec-1',)).fetchone())
        reconciled_files = list((rec_service.root / 'results').glob(r_task['id'] + '.reconciled.*'))
        self.assertEqual(reconciled_files, [])

    def test_lease_locks_fails_closed_when_retry_limit_exceeded(self):
        counter = [0]

        def unstable():
            counter[0] += 1
            return [f'task:flip-{counter[0]}']

        with self.assertRaises(HubError) as err:
            with self.service.verification.lease_locks(unstable, max_attempts=3):
                self.fail('should not enter body when lock key never stabilizes')
        self.assertEqual(err.exception.code, 'CONTROLLER_STALE')

    def test_legacy_unattached_task_with_data_work_item_id_fails_closed(self):
        wid = ensure_work_item(self.service, 'wi-legacy-unattached')
        lease = self.service.call('claim_controller', dict(
            request_id='claim-leg-unatt', task_id=wid, controller_id='leg-owner'))

        # Manually construct legacy DB state: task has data.work_item_id=wid, NO row in work_item_members.
        legacy = self.service.store.create('leg-unatt-1', dict(
            agent='fake', prompt='legacy work', cwd=str(self.root), mode='read_only',
            timeout_seconds=60, work_item_id=wid))
        self.service.store.update(legacy['id'], state='succeeded', session_id='sess-leg-1')
        self.assertIsNone(self.service.work_items.membership(legacy['id']))
        self.assertEqual(self.service.store.get(legacy['id'])['work_item_id'], wid)

        activity = {'kind': 'system', 'title': 'note', 'text': 'hi'}
        # Missing/wrong epoch MUST be rejected for record_activity, continue_task, switch_executor.
        with self.assertRaises(HubError) as err:
            self.service.call('record_activity', dict(
                request_id='leg-act-fail', task_id=legacy['id'], event_id='e1', activity=activity))
        self.assertEqual(err.exception.code, 'CONTROLLER_STALE')
        with self.assertRaises(HubError) as err:
            self.service.call('continue_task', dict(
                request_id='leg-cont-fail', task_id=legacy['id'], prompt='more'))
        self.assertEqual(err.exception.code, 'CONTROLLER_STALE')
        self.assertIsNone(self.service.store.by_request('leg-cont-fail'))
        with self.assertRaises(HubError) as err:
            self.service.call('switch_executor', dict(
                request_id='leg-sw-fail', task_id=legacy['id'], agent='fake', mode='read_only', prompt='sw'))
        self.assertEqual(err.exception.code, 'CONTROLLER_STALE')
        self.assertIsNone(self.service.store.by_request('leg-sw-fail'))

        # External caller cannot smuggle _auto_rework_run_id to bypass lease.
        with self.assertRaises(HubError) as err:
            self.service.call('continue_task', dict(
                request_id='leg-smuggle', task_id=legacy['id'], prompt='more',
                _auto_rework_run_id='fake-run'))
        self.assertEqual(err.exception.code, 'INVALID_ARGUMENT')

        # With correct work-item lease, record_activity and continue_task succeed!
        rec = self.service.call('record_activity', dict(
            request_id='leg-act-ok', task_id=legacy['id'], event_id='e-ok', activity=activity,
            controller_id='leg-owner', controller_epoch=lease['controller_epoch']))
        self.assertEqual(rec['event_id'], 'e-ok')
        child = self.service.call('continue_task', dict(
            request_id='leg-cont-ok', task_id=legacy['id'], prompt='authorized continuation',
            controller_id='leg-owner', controller_epoch=lease['controller_epoch']))
        self.assertEqual(child['parent_id'], legacy['id'])
        self.assertEqual(self.service.work_items.membership(child['id'])['work_item_id'], wid)

        # Parent-chain inheritance: child without data.work_item_id or membership still inherits parent's wid.
        grandchild_raw = self.service.store.create('leg-chain-child', dict(
            agent='fake', prompt='chain', cwd=str(self.root), mode='read_only',
            timeout_seconds=60, parent_id=legacy['id']))
        self.service.store.update(grandchild_raw['id'], state='succeeded', session_id='sess-chain')
        with self.assertRaises(HubError) as err:
            self.service.call('record_activity', dict(
                request_id='chain-act-fail', task_id=grandchild_raw['id'], event_id='ec1', activity=activity))
        self.assertEqual(err.exception.code, 'CONTROLLER_STALE')

        # Conflict between work_item_members and data.work_item_id fails closed with WORK_ITEM_CONFLICT.
        wid2 = ensure_work_item(self.service, 'wi-conflict-other')
        conflict_task = self.service.store.create('conflict-task-1', dict(
            agent='fake', prompt='conf', cwd=str(self.root), mode='read_only',
            timeout_seconds=60, work_item_id=wid2))
        with self.service.store.connection(write=True) as db:
            db.execute(
                'INSERT INTO work_item_members(work_item_id,task_id,relation,related_task_id,linked_at,link_request_id) '
                'VALUES (?,?,?,?,?,?)',
                (wid, conflict_task['id'], 'linked', None, time.time(), 'manual-conflict'))
        with self.assertRaises(HubError) as err:
            self.service.call('record_activity', dict(
                request_id='conf-act', task_id=conflict_task['id'], event_id='ec2', activity=activity,
                controller_id='leg-owner', controller_epoch=lease['controller_epoch']))
        self.assertEqual(err.exception.code, 'WORK_ITEM_CONFLICT')

    def test_child_in_unclaimed_work_item_serialized_with_root_claim(self):
        """P1-A: child c in unclaimed work item A falls back to root r's legacy lease;
        concurrent claim_controller(r) must serialize on task:r so stale epoch cannot write."""
        wid_a = ensure_work_item(self.service, 'wi-p1a-unclaimed')
        root = self.service.store.create('p1a-root', dict(
            agent='fake', prompt='root', cwd=str(self.root), mode='read_only', timeout_seconds=60))
        child = self.service.store.create('p1a-child', dict(
            agent='fake', prompt='child', cwd=str(self.root), mode='read_only',
            timeout_seconds=60, parent_id=root['id']))
        # Root holds legacy per-root lease epoch 1; work item A is unclaimed.
        lease1 = self.service.call('claim_controller', dict(
            request_id='p1a-claim-1', task_id=root['id'], controller_id='ctrl-old'))
        self.assertEqual(lease1['controller_epoch'], 1)
        self.assertIsNone(lease1['work_item_id'])
        # Link child c into unclaimed work item A (requires root's lease epoch 1).
        self.service.call('link_task', dict(
            request_id='p1a-link-c', work_item_id=wid_a, task_id=child['id'],
            relation='linked', controller_id='ctrl-old', controller_epoch=1))
        # Verify unified lock set for c includes BOTH task:root and wi:A.
        self.assertEqual(
            self.service.verification.lease_lock_keys(child['id']),
            tuple(sorted(('task:' + root['id'], 'wi:' + wid_a))),
        )
        # Barrier test 1: force claim_controller(r) to hold task:r and bump epoch to 2
        # while record_activity(c, epoch=1) arrives concurrently; stale write must be rejected
        # with zero activity residue.
        barrier = threading.Barrier(2)
        orig_claim = self.service.verification.claim
        out = {}

        def wrapped_claim(request_id, task_id, controller_id):
            barrier.wait(3)
            time.sleep(0.05)  # Hold task:r while record_activity waits for {task:r, wi:A}.
            return orig_claim(request_id, task_id, controller_id)

        def do_claim_root():
            out['claim'] = self.service.call('claim_controller', dict(
                request_id='p1a-claim-2', task_id=root['id'], controller_id='ctrl-new'))

        def do_stale_write():
            barrier.wait(3)
            try:
                out['activity'] = self.service.call('record_activity', dict(
                    request_id='p1a-act-stale', task_id=child['id'], event_id='ev-stale',
                    activity={'kind': 'system', 'title': 'stale', 'text': 'must fail'},
                    controller_id='ctrl-old', controller_epoch=1))
            except HubError as err:
                out['activity_error'] = err.code

        with patch.object(self.service.verification, 'claim', side_effect=wrapped_claim):
            t1 = threading.Thread(target=do_claim_root)
            t2 = threading.Thread(target=do_stale_write)
            t1.start(); t2.start()
            t1.join(5); t2.join(5)

        self.assertEqual(out['claim']['controller_epoch'], 2)
        self.assertEqual(out.get('activity_error'), 'CONTROLLER_STALE')
        self.assertNotIn('activity', out)
        events = self.service.store.events(child['id'])['events']
        self.assertFalse(any(e['kind'] == 'activity' for e in events))

        # Barrier test 2: controlled op on c enters check_controller first; claim_controller(r)
        # must block on task:r until record_activity finishes (no interleaving between check and write).
        barrier2 = threading.Barrier(2)
        claim_finished = threading.Event()
        write_finished = threading.Event()
        orig_record = self.service.record_activity
        out2 = {}

        def wrapped_record(*args, **kwargs):
            barrier2.wait(3)
            time.sleep(0.05)  # If claim_controller wasn't blocked on task:r, it would finish here.
            out2['claim_finished_during_write'] = claim_finished.is_set()
            res = orig_record(*args, **kwargs)
            write_finished.set()
            return res

        def do_valid_write():
            out2['activity'] = self.service.call('record_activity', dict(
                request_id='p1a-act-ok', task_id=child['id'], event_id='ev-ok',
                activity={'kind': 'system', 'title': 'valid', 'text': 'epoch 2'},
                controller_id='ctrl-new', controller_epoch=2))

        def do_claim_3():
            barrier2.wait(3)
            out2['claim'] = self.service.call('claim_controller', dict(
                request_id='p1a-claim-3', task_id=root['id'], controller_id='ctrl-3'))
            claim_finished.set()

        with patch.object(self.service, 'record_activity', side_effect=wrapped_record):
            t1 = threading.Thread(target=do_valid_write)
            t2 = threading.Thread(target=do_claim_3)
            t1.start(); t2.start()
            t1.join(5); t2.join(5)

        self.assertFalse(out2.get('claim_finished_during_write'))
        self.assertEqual(out2['activity']['event_id'], 'ev-ok')
        self.assertEqual(out2['claim']['controller_epoch'], 3)

    def test_concurrent_work_item_claim_and_member_root_claim_strictly_increasing_epoch(self):
        """P1-A: concurrent claim_controller on work item X and on member root r
        must serialize and produce strictly increasing epochs."""
        # Case 1: member root r is directly in X with a legacy root lease.
        wid = ensure_work_item(self.service, 'wi-p1a-epoch-race')
        r1 = self.service.call('submit_task', dict(
            request_id='p1a-er-1', agent='fake', prompt='r1', cwd=str(self.root),
            mode='read_only', work_item_id=wid))
        with self.service.store.connection(write=True) as db:
            db.execute('INSERT INTO controllers(root_task_id, controller_id, epoch) VALUES (?,?,?)',
                       (r1['id'], 'legacy', 4))
        self.assertIn('task:' + r1['id'],
                      self.service.verification.lease_lock_keys(wid, allow_work_item=True, for_claim=True))
        self.assertIn('wi:' + wid,
                      self.service.verification.lease_lock_keys(wid, allow_work_item=True, for_claim=True))

        barrier = threading.Barrier(2)
        res = {}

        def claim_wi():
            barrier.wait(3)
            res['wi'] = self.service.call('claim_controller', dict(
                request_id='p1a-er-cwi', task_id=wid, controller_id='ctrl-wi'))

        def claim_root():
            barrier.wait(3)
            res['root'] = self.service.call('claim_controller', dict(
                request_id='p1a-er-cr', task_id=r1['id'], controller_id='ctrl-r'))

        t1, t2 = threading.Thread(target=claim_wi), threading.Thread(target=claim_root)
        t1.start(); t2.start()
        t1.join(5); t2.join(5)
        epochs = sorted([res['wi']['controller_epoch'], res['root']['controller_epoch']])
        self.assertEqual(epochs, [5, 6])

        # Case 2: child c is in X, parent root r is NOT in X; root claim enters first and holds task:r
        # while work-item claim waits on {task:r, wi:X}, ensuring X's epoch > r's new epoch.
        wid2 = ensure_work_item(self.service, 'wi-p1a-epoch-race-2')
        r2 = self.service.store.create('p1a-er2-root', dict(
            agent='fake', prompt='r2', cwd=str(self.root), mode='read_only', timeout_seconds=60))
        c2 = self.service.store.create('p1a-er2-child', dict(
            agent='fake', prompt='c2', cwd=str(self.root), mode='read_only',
            timeout_seconds=60, parent_id=r2['id']))
        self.service.call('link_task', dict(
            request_id='p1a-er2-link', work_item_id=wid2, task_id=c2['id'], relation='linked'))
        self.assertEqual(
            self.service.verification.lease_lock_keys(wid2, allow_work_item=True, for_claim=True),
            tuple(sorted(('task:' + r2['id'], 'wi:' + wid2))),
        )
        barrier2 = threading.Barrier(2)
        orig_claim = self.service.verification.claim
        res2 = {}

        def wrapped_claim2(request_id, task_id, controller_id):
            if task_id == r2['id']:
                barrier2.wait(3)
                time.sleep(0.05)  # Hold task:r while claim(wid2) waits on {task:r, wi:wid2}.
            return orig_claim(request_id, task_id, controller_id)

        def claim_r2():
            res2['root'] = self.service.call('claim_controller', dict(
                request_id='p1a-er2-cr', task_id=r2['id'], controller_id='ctrl-r2'))

        def claim_wi2():
            barrier2.wait(3)
            res2['wi'] = self.service.call('claim_controller', dict(
                request_id='p1a-er2-cwi', task_id=wid2, controller_id='ctrl-wi2'))

        with patch.object(self.service.verification, 'claim', side_effect=wrapped_claim2):
            t1, t2 = threading.Thread(target=claim_r2), threading.Thread(target=claim_wi2)
            t1.start(); t2.start()
            t1.join(5); t2.join(5)
        self.assertEqual(res2['root']['controller_epoch'], 1)
        self.assertEqual(res2['wi']['controller_epoch'], 2)
        self.assertGreater(res2['wi']['controller_epoch'], res2['root']['controller_epoch'])

    def test_link_task_rejects_cross_work_item_lineage_conflict_at_write_time(self):
        """P1-B: linking parent and child into different work items must fail at write time
        with WORK_ITEM_CONFLICT and zero residue, in both child-first and parent-first orders."""
        wid_a = ensure_work_item(self.service, 'wi-p1b-a')
        wid_b = ensure_work_item(self.service, 'wi-p1b-b')

        # Sequence 1 (child first, then parent into different work item).
        p1 = self.service.store.create('p1b-p1', dict(
            agent='fake', prompt='p1', cwd=str(self.root), mode='read_only', timeout_seconds=60))
        m1 = self.service.store.create('p1b-m1', dict(
            agent='fake', prompt='m1', cwd=str(self.root), mode='read_only',
            timeout_seconds=60, parent_id=p1['id']))
        c1 = self.service.store.create('p1b-c1', dict(
            agent='fake', prompt='c1', cwd=str(self.root), mode='read_only',
            timeout_seconds=60, parent_id=m1['id']))
        self.service.call('link_task', dict(
            request_id='p1b-link-c1-a', work_item_id=wid_a, task_id=c1['id'], relation='linked'))

        counts_before = self._counts()
        with self.assertRaises(HubError) as err:
            self.service.call('link_task', dict(
                request_id='p1b-link-p1-b', work_item_id=wid_b, task_id=p1['id'], relation='linked'))
        self.assertEqual(err.exception.code, 'WORK_ITEM_CONFLICT')
        self.assertEqual(self._counts(), counts_before)
        self.assertIsNone(self.service.work_items.membership(p1['id']))
        with self.service.store.connection() as db:
            self.assertIsNone(db.execute(
                'SELECT * FROM work_item_requests WHERE request_id=?', ('p1b-link-p1-b',)).fetchone())
        # c1 is NOT wedged: controlled operations on c1 still work normally.
        act = self.service.call('record_activity', dict(
            request_id='p1b-c1-act', task_id=c1['id'], event_id='ev-c1',
            activity={'kind': 'system', 'title': 'ok', 'text': 'not wedged'}))
        self.assertEqual(act['event_id'], 'ev-c1')

        # Sequence 2 (reverse order: parent first into A, then child into B).
        p2 = self.service.store.create('p1b-p2', dict(
            agent='fake', prompt='p2', cwd=str(self.root), mode='read_only', timeout_seconds=60))
        c2 = self.service.store.create('p1b-c2', dict(
            agent='fake', prompt='c2', cwd=str(self.root), mode='read_only',
            timeout_seconds=60, parent_id=p2['id']))
        self.service.call('link_task', dict(
            request_id='p1b-link-p2-a', work_item_id=wid_a, task_id=p2['id'], relation='linked'))
        counts_before2 = self._counts()
        with self.assertRaises(HubError) as err:
            self.service.call('link_task', dict(
                request_id='p1b-link-c2-b', work_item_id=wid_b, task_id=c2['id'], relation='linked'))
        self.assertEqual(err.exception.code, 'WORK_ITEM_CONFLICT')
        self.assertEqual(self._counts(), counts_before2)
        self.assertIsNone(self.service.work_items.membership(c2['id']))

        # Sequence 3 (legacy data.work_item_id on descendant blocks parent link into another work item).
        p3 = self.service.store.create('p1b-p3', dict(
            agent='fake', prompt='p3', cwd=str(self.root), mode='read_only', timeout_seconds=60))
        c3 = self.service.store.create('p1b-c3', dict(
            agent='fake', prompt='c3', cwd=str(self.root), mode='read_only',
            timeout_seconds=60, parent_id=p3['id'], work_item_id=wid_a))
        self.assertIsNone(self.service.work_items.membership(c3['id']))
        with self.assertRaises(HubError) as err:
            self.service.call('link_task', dict(
                request_id='p1b-link-p3-b', work_item_id=wid_b, task_id=p3['id'], relation='linked'))
        self.assertEqual(err.exception.code, 'WORK_ITEM_CONFLICT')
        self.assertIsNone(self.service.work_items.membership(p3['id']))

        # Same work item: repeated link (same or new request_id) is idempotent, and linking
        # parent + child into the same work item succeeds.
        same_replay = self.service.call('link_task', dict(
            request_id='p1b-link-c1-a', work_item_id=wid_a, task_id=c1['id'], relation='linked'))
        self.assertEqual(same_replay['work_item_id'], wid_a)
        same_new_req = self.service.call('link_task', dict(
            request_id='p1b-link-c1-a-2', work_item_id=wid_a, task_id=c1['id'], relation='linked'))
        self.assertTrue(same_new_req['already_linked'])
        parent_same = self.service.call('link_task', dict(
            request_id='p1b-link-p1-a', work_item_id=wid_a, task_id=p1['id'], relation='linked'))
        self.assertEqual(parent_same['work_item_id'], wid_a)

    def test_work_item_member_roots_memoizes_deep_chain_without_full_table_scan(self):
        """Performance: claiming a work item with a deep member chain resolves roots via
        work_item_members + memoization without scanning unrelated tasks."""
        wid = ensure_work_item(self.service, 'wi-deep-chain')
        other_wid = ensure_work_item(self.service, 'wi-unrelated')
        # Create unrelated tasks that must not be scanned.
        for i in range(10):
            self.service.store.create(f'unrel-{i}', dict(
                agent='fake', prompt='u', cwd=str(self.root), mode='read_only',
                timeout_seconds=60, work_item_id=other_wid))
        # Build a 25-node parent chain and attach all nodes to wid.
        prev = None
        chain_ids = []
        for i in range(25):
            spec = dict(agent='fake', prompt=f'n{i}', cwd=str(self.root),
                        mode='read_only', timeout_seconds=60)
            if prev is not None:
                spec['parent_id'] = prev
            node = self.service.store.create(f'chain-{i}', spec)
            self.service.work_items.attach(wid, node['id'], 'linked', request_id=f'att-{i}')
            chain_ids.append(node['id'])
            prev = node['id']
        with self.service.store.connection(write=True) as db:
            db.execute('INSERT INTO controllers(root_task_id, controller_id, epoch) VALUES (?,?,?)',
                       (chain_ids[0], 'old-c', 7))
        with self.service.store.connection() as db:
            roots = self.service.verification._work_item_member_roots_db(db, wid)
        self.assertEqual(roots, {chain_ids[0]})
        lease = self.service.call('claim_controller', dict(
            request_id='claim-deep', task_id=wid, controller_id='new-c'))
        self.assertEqual(lease['controller_epoch'], 8)

    def test_legacy_data_only_member_prevents_stale_credential_revival(self):
        """Legacy task with only data.work_item_id (no work_item_members row) and a root lease Y/2
        must enter the claim lock set and epoch continuity so X/1 and Y/2 cannot be revived."""
        wid = ensure_work_item(self.service, 'wi-legacy-revival')
        r = self.service.store.create('leg-rev-r', dict(
            agent='fake', prompt='legacy root', cwd=str(self.root),
            mode='read_only', timeout_seconds=60, work_item_id=wid))
        self.assertIsNone(self.service.work_items.membership(r['id']))
        with self.service.store.connection(write=True) as db:
            db.execute('INSERT INTO controllers(root_task_id, controller_id, epoch) VALUES (?,?,?)',
                       (r['id'], 'Y', 2))

        keys = self.service.verification.lease_lock_keys(wid, allow_work_item=True, for_claim=True)
        self.assertIn('task:' + r['id'], keys)
        self.assertIn('wi:' + wid, keys)

        lease = self.service.call('claim_controller', dict(
            request_id='claim-leg-rev', task_id=wid, controller_id='X'))
        self.assertEqual(lease['work_item_id'], wid)
        self.assertEqual(lease['controller_id'], 'X')
        self.assertGreater(lease['controller_epoch'], 2)
        self.assertEqual(lease['controller_epoch'], 3)

        # Both previously-expired X/1 and legacy root lease Y/2 must be rejected.
        for cid, ep, req in (('X', 1, 'act-x1'), ('Y', 2, 'act-y2')):
            with self.assertRaises(HubError) as err:
                self.service.call('record_activity', dict(
                    request_id=req, task_id=r['id'], event_id='ev-' + req,
                    activity={'kind': 'system', 'title': 'stale', 'text': 'must fail'},
                    controller_id=cid, controller_epoch=ep))
            self.assertEqual(err.exception.code, 'CONTROLLER_STALE')
            with self.assertRaises(HubError) as err2:
                self.service.verification.check_work_item_controller(wid, cid, ep)
            self.assertEqual(err2.exception.code, 'CONTROLLER_STALE')

        # Active lease X/3 is accepted.
        ok = self.service.call('record_activity', dict(
            request_id='act-x3', task_id=r['id'], event_id='ev-x3',
            activity={'kind': 'system', 'title': 'ok', 'text': 'epoch 3'},
            controller_id='X', controller_epoch=3))
        self.assertEqual(ok['event_id'], 'ev-x3')

    def test_mixed_member_rows_and_data_only_tasks_lock_set_and_index_plan(self):
        """Mixed work item with work_item_members rows and data.work_item_id-only tasks
        includes roots from both sources in lock keys, and the tasks query uses tasks_work_item index."""
        wid = ensure_work_item(self.service, 'wi-mixed-sources')
        # Source 1: work_item_members row on child whose parent root is unattached.
        r_row = self.service.store.create('mix-r-row', dict(
            agent='fake', prompt='r-row', cwd=str(self.root), mode='read_only', timeout_seconds=60))
        c_row = self.service.store.create('mix-c-row', dict(
            agent='fake', prompt='c-row', cwd=str(self.root), mode='read_only',
            timeout_seconds=60, parent_id=r_row['id']))
        self.service.work_items.attach(wid, c_row['id'], 'linked', request_id='mix-att-c')

        # Source 2a: root task with only data.work_item_id (no work_item_members row).
        r_data = self.service.store.create('mix-r-data', dict(
            agent='fake', prompt='r-data', cwd=str(self.root), mode='read_only',
            timeout_seconds=60, work_item_id=wid))
        self.assertIsNone(self.service.work_items.membership(r_data['id']))

        # Source 2b: child task with only data.work_item_id whose parent root has no work_item_id.
        r_child_data = self.service.store.create('mix-r-cdata', dict(
            agent='fake', prompt='r-cdata', cwd=str(self.root), mode='read_only', timeout_seconds=60))
        c_child_data = self.service.store.create('mix-c-cdata', dict(
            agent='fake', prompt='c-cdata', cwd=str(self.root), mode='read_only',
            timeout_seconds=60, parent_id=r_child_data['id'], work_item_id=wid))
        self.assertIsNone(self.service.work_items.membership(c_child_data['id']))

        expected_roots = {r_row['id'], r_data['id'], r_child_data['id']}
        with self.service.store.connection() as db:
            self.assertEqual(
                self.service.verification._work_item_member_roots_db(db, wid),
                expected_roots,
            )
            idx_row = db.execute(
                "SELECT name, sql FROM sqlite_master WHERE type='index' AND name='tasks_work_item'"
            ).fetchone()
            self.assertIsNotNone(idx_row)
            self.assertIn("json_extract(data, '$.work_item_id')", idx_row['sql'])
            plan_rows = db.execute(
                "EXPLAIN QUERY PLAN SELECT id FROM tasks WHERE json_extract(data, '$.work_item_id') = ?",
                (wid,),
            ).fetchall()
            plan_text = ' | '.join(str(r['detail']) for r in plan_rows)
            self.assertIn('tasks_work_item', plan_text)

        lock_keys = self.service.verification.lease_lock_keys(wid, allow_work_item=True, for_claim=True)
        expected_keys = tuple(sorted(['wi:' + wid] + ['task:' + root for root in expected_roots]))
        self.assertEqual(lock_keys, expected_keys)


if __name__ == '__main__':
    unittest.main()
