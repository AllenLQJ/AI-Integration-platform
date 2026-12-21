"""Property-based tests for controller lease fencing, epoch monotonicity, and idempotency."""
import os
import tempfile
import threading
import unittest
from pathlib import Path

import hypothesis.configuration

hypothesis.configuration.set_hypothesis_home_dir(
    os.path.join(tempfile.gettempdir(), f'agent-hub-hypothesis-{os.getpid()}')
)

from hypothesis import given, settings
from hypothesis import strategies as st

from agent_hub.models import HubError
from agent_hub.service import Service

try:
    from hub_fixtures import Fake, ensure_work_item
except ImportError:
    from tests.hub_fixtures import Fake, ensure_work_item


def _db_counts(service):
    with service.store.connection() as db:
        return (
            db.execute('SELECT count(*) FROM tasks').fetchone()[0],
            db.execute('SELECT count(*) FROM events').fetchone()[0],
            db.execute('SELECT count(*) FROM work_item_members').fetchone()[0],
            db.execute('SELECT count(*) FROM work_item_requests').fetchone()[0],
            db.execute('SELECT count(*) FROM activity_receipts').fetchone()[0],
        )


class ControllerLeasePropertyTests(unittest.TestCase):
    @settings(max_examples=25, deadline=None, derandomize=True, database=None)
    @given(
        ops=st.lists(
            st.tuples(
                st.sampled_from([
                    'claim_wi',
                    'claim_member',
                    'submit_fresh',
                    'submit_stale',
                    'activity_fresh',
                    'activity_stale',
                    'link_fresh',
                    'link_stale',
                    'replay_claim',
                    'replay_submit',
                    'replay_activity',
                ]),
                st.sampled_from(['ctrl-a', 'ctrl-b', 'ctrl-c']),
            ),
            min_size=5,
            max_size=25,
        )
    )
    def test_interleaved_lease_operations_and_zero_residue(self, ops):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service = Service(root / 'data', {'fake': Fake()}, per_agent_concurrency={'fake': 0})
            try:
                wid = ensure_work_item(service, request_id='wi-prop')
                seed_task = service.call('submit_task', {
                    'request_id': 'seed-task',
                    'agent': 'fake',
                    'prompt': 'seed',
                    'cwd': str(root),
                    'mode': 'read_only',
                    'work_item_id': wid,
                })
                members = [seed_task['id']]
                current_ctrl = None
                current_epoch = 0
                claim_history = []     # list of (args, response)
                submit_history = []    # list of (args, response)
                activity_history = []  # list of (args, response)
                seq = 0

                for op, cid in ops:
                    seq += 1
                    rid = f'req-{seq}'

                    if op in {'claim_wi', 'claim_member'}:
                        target = wid if (op == 'claim_wi' or not members) else members[seq % len(members)]
                        args = {'request_id': rid, 'task_id': target, 'controller_id': cid}
                        res = service.call('claim_controller', args)
                        self.assertEqual(res['work_item_id'], wid)
                        self.assertEqual(res['controller_id'], cid)
                        self.assertEqual(res['controller_epoch'], current_epoch + 1)
                        current_ctrl = cid
                        current_epoch = res['controller_epoch']
                        claim_history.append((dict(args), dict(res)))

                    elif op == 'submit_fresh':
                        args = {
                            'request_id': rid,
                            'agent': 'fake',
                            'prompt': f'work-{seq}',
                            'cwd': str(root),
                            'mode': 'read_only',
                            'work_item_id': wid,
                        }
                        if current_epoch > 0:
                            args['controller_id'] = current_ctrl
                            args['controller_epoch'] = current_epoch
                        res = service.call('submit_task', args)
                        members.append(res['id'])
                        submit_history.append((dict(args), res))

                    elif op == 'submit_stale':
                        if current_epoch == 0:
                            continue
                        stale_epoch = current_epoch - 1 if cid == current_ctrl else current_epoch
                        before = _db_counts(service)
                        with self.assertRaises(HubError) as ctx:
                            service.call('submit_task', {
                                'request_id': rid,
                                'agent': 'fake',
                                'prompt': f'stale-{seq}',
                                'cwd': str(root),
                                'mode': 'read_only',
                                'work_item_id': wid,
                                'controller_id': cid,
                                'controller_epoch': stale_epoch,
                            })
                        self.assertIn(ctx.exception.code, {'CONTROLLER_STALE', 'CONTROLLER_REQUIRED'})
                        self.assertEqual(_db_counts(service), before)

                    elif op == 'activity_fresh':
                        tid = members[seq % len(members)]
                        args = {
                            'request_id': rid,
                            'task_id': tid,
                            'event_id': f'ev-{seq}',
                            'activity': {'kind': 'system', 'title': f'step-{seq}'},
                        }
                        if current_epoch > 0:
                            args['controller_id'] = current_ctrl
                            args['controller_epoch'] = current_epoch
                        res = service.call('record_activity', args)
                        self.assertTrue(res['ok'])
                        activity_history.append((dict(args), dict(res)))

                    elif op == 'activity_stale':
                        if current_epoch == 0:
                            continue
                        tid = members[seq % len(members)]
                        stale_epoch = current_epoch - 1 if cid == current_ctrl else current_epoch
                        before = _db_counts(service)
                        with self.assertRaises(HubError) as ctx:
                            service.call('record_activity', {
                                'request_id': rid,
                                'task_id': tid,
                                'event_id': f'ev-stale-{seq}',
                                'activity': {'kind': 'system', 'title': 'stale'},
                                'controller_id': cid,
                                'controller_epoch': stale_epoch,
                            })
                        self.assertIn(ctx.exception.code, {'CONTROLLER_STALE', 'CONTROLLER_REQUIRED'})
                        self.assertEqual(_db_counts(service), before)

                    elif op == 'link_fresh':
                        # Submit an unlinked task first, then link it to wid using latest epoch.
                        other = service.submit(f'indep-{seq}', 'fake', f'indep-{seq}', str(root), 'read_only')
                        args = {
                            'request_id': rid,
                            'work_item_id': wid,
                            'task_id': other['id'],
                            'relation': 'linked',
                        }
                        if current_epoch > 0:
                            args['controller_id'] = current_ctrl
                            args['controller_epoch'] = current_epoch
                        res = service.call('link_task', args)
                        self.assertEqual(res['work_item_id'], wid)
                        members.append(other['id'])

                    elif op == 'link_stale':
                        if current_epoch == 0:
                            continue
                        other = service.submit(f'indep-stale-{seq}', 'fake', f'indep-stale-{seq}', str(root), 'read_only')
                        stale_epoch = current_epoch - 1 if cid == current_ctrl else current_epoch
                        before = _db_counts(service)
                        with self.assertRaises(HubError) as ctx:
                            service.call('link_task', {
                                'request_id': rid,
                                'work_item_id': wid,
                                'task_id': other['id'],
                                'relation': 'linked',
                                'controller_id': cid,
                                'controller_epoch': stale_epoch,
                            })
                        self.assertIn(ctx.exception.code, {'CONTROLLER_STALE', 'CONTROLLER_REQUIRED'})
                        self.assertEqual(_db_counts(service), before)

                    elif op == 'replay_claim' and claim_history:
                        args, expected = claim_history[-1]
                        before = _db_counts(service)
                        actual = service.call('claim_controller', dict(args))
                        self.assertEqual(actual, expected)
                        self.assertEqual(_db_counts(service), before)

                    elif op == 'replay_submit' and submit_history:
                        args, expected = submit_history[-1]
                        before = _db_counts(service)
                        replay_args = dict(args)
                        if current_epoch > 0:
                            # Same-content replay succeeds regardless of current epoch.
                            replay_args['controller_id'] = cid
                            replay_args['controller_epoch'] = current_epoch
                        actual = service.call('submit_task', replay_args)
                        self.assertEqual(actual['id'], expected['id'])
                        self.assertEqual(_db_counts(service), before)

                    elif op == 'replay_activity' and activity_history:
                        args, expected = activity_history[-1]
                        before = _db_counts(service)
                        replay_args = dict(args)
                        if current_epoch > 0:
                            replay_args['controller_id'] = current_ctrl
                            replay_args['controller_epoch'] = current_epoch
                        actual = service.call('record_activity', replay_args)
                        self.assertEqual(actual, expected)
                        self.assertEqual(_db_counts(service), before)
            finally:
                service.close()

    def test_multithreaded_claim_and_submit_epochs_strictly_monotonic(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service = Service(root / 'data', {'fake': Fake()}, per_agent_concurrency={'fake': 0})
            try:
                wid = ensure_work_item(service, request_id='wi-mt')
                claimed_epochs = []
                errors = []
                lock = threading.Lock()
                barrier = threading.Barrier(3)

                def worker(worker_idx):
                    cid = f'ctrl-{worker_idx}'
                    barrier.wait()
                    for step in range(8):
                        try:
                            try:
                                lease = service.call('claim_controller', {
                                    'request_id': f'claim-{worker_idx}-{step}',
                                    'task_id': wid,
                                    'controller_id': cid,
                                })
                            except HubError as exc:
                                if exc.code == 'CONTROLLER_STALE':
                                    continue
                                raise
                            epoch = lease['controller_epoch']
                            with lock:
                                claimed_epochs.append(epoch)
                            try:
                                service.call('submit_task', {
                                    'request_id': f'sub-{worker_idx}-{step}',
                                    'agent': 'fake',
                                    'prompt': 'mt',
                                    'cwd': str(root),
                                    'mode': 'read_only',
                                    'work_item_id': wid,
                                    'controller_id': cid,
                                    'controller_epoch': epoch,
                                })
                            except HubError as exc:
                                # Another thread may have claimed a newer epoch in between.
                                if exc.code != 'CONTROLLER_STALE':
                                    raise
                        except BaseException as exc:  # noqa: BLE001
                            with lock:
                                errors.append(exc)

                threads = [threading.Thread(target=worker, args=(i,)) for i in range(3)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=15)
                    self.assertFalse(t.is_alive(), 'worker thread did not exit within timeout')

                self.assertEqual(errors, [])
                self.assertGreater(len(claimed_epochs), 0)
                self.assertEqual(sorted(claimed_epochs), list(range(1, len(claimed_epochs) + 1)))
            finally:
                service.close()


if __name__ == '__main__':
    unittest.main()
