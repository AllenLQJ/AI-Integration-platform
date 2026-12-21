"""Property-based tests for request idempotency and restart recovery invariants."""
import os
import tempfile
import unittest
from pathlib import Path

import hypothesis.configuration

hypothesis.configuration.set_hypothesis_home_dir(
    os.path.join(tempfile.gettempdir(), f'agent-hub-hypothesis-{os.getpid()}')
)

from hypothesis import given, settings
from hypothesis import strategies as st

from agent_hub.models import TERMINAL, HubError
from agent_hub.service import Service
from agent_hub.store import WORKER_HELD_STATES, Store

try:
    from hub_fixtures import Fake, ensure_work_item
except ImportError:
    from tests.hub_fixtures import Fake, ensure_work_item

_SAFE_ID = st.text(
    alphabet=st.characters(whitelist_categories=('Lu', 'Ll', 'Nd'), whitelist_characters='_-:'),
    min_size=1,
    max_size=24,
)
_SAFE_TEXT = st.text(
    alphabet=st.characters(blacklist_characters='\x00', blacklist_categories=('Cs',)),
    min_size=1,
    max_size=40,
)
_ALL_STATES = sorted(WORKER_HELD_STATES | TERMINAL | {'queued'})


class IdempotencyAndRecoveryPropertyTests(unittest.TestCase):
    @settings(max_examples=25, deadline=None, derandomize=True, database=None)
    @given(
        req_sub=_SAFE_ID,
        req_act=_SAFE_ID,
        req_claim=_SAFE_ID,
        prompt=_SAFE_TEXT,
        title=_SAFE_TEXT,
        ctrl=_SAFE_ID,
    )
    def test_submit_record_activity_and_claim_idempotency(
        self, req_sub, req_act, req_claim, prompt, title, ctrl
    ):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service = Service(root / 'data', {'fake': Fake()}, per_agent_concurrency={'fake': 0})
            try:
                wid = ensure_work_item(service, request_id='wi-idem')
                sub_args = {
                    'request_id': req_sub,
                    'agent': 'fake',
                    'prompt': prompt,
                    'cwd': str(root),
                    'mode': 'read_only',
                    'work_item_id': wid,
                }
                t1 = service.call('submit_task', dict(sub_args))
                t2 = service.call('submit_task', dict(sub_args))
                self.assertEqual(t1['id'], t2['id'])
                self.assertEqual(t1['state'], t2['state'])

                # Different content with same request_id must raise REQUEST_CONFLICT.
                with self.assertRaises(HubError) as ctx:
                    service.call('submit_task', dict(sub_args, prompt=prompt + '!'))
                self.assertEqual(ctx.exception.code, 'REQUEST_CONFLICT')

                claim_args = {
                    'request_id': req_claim,
                    'task_id': wid,
                    'controller_id': ctrl,
                }
                c1 = service.call('claim_controller', dict(claim_args))
                c2 = service.call('claim_controller', dict(claim_args))
                self.assertEqual(c1, c2)
                self.assertEqual(c1['controller_epoch'], 1)

                with self.assertRaises(HubError) as ctx:
                    service.call('claim_controller', dict(claim_args, controller_id=ctrl + '-other'))
                self.assertEqual(ctx.exception.code, 'IDEMPOTENCY_CONFLICT')

                act_args = {
                    'request_id': req_act,
                    'task_id': t1['id'],
                    'event_id': 'ev-1',
                    'activity': {'kind': 'system', 'title': title},
                    'controller_id': ctrl,
                    'controller_epoch': 1,
                }
                a1 = service.call('record_activity', dict(act_args))
                a2 = service.call('record_activity', dict(act_args))
                self.assertEqual(a1, a2)

                with self.assertRaises(HubError) as ctx:
                    service.call('record_activity', dict(
                        act_args, activity={'kind': 'system', 'title': title + '!'}))
                self.assertEqual(ctx.exception.code, 'REQUEST_CONFLICT')
            finally:
                service.close()

    @settings(max_examples=30, deadline=None, derandomize=True, database=None)
    @given(
        specs=st.lists(
            st.tuples(
                st.sampled_from(_ALL_STATES),
                st.sampled_from(['read_only', 'edit_worktree']),
                st.booleans(),  # has_existing_workspace
            ),
            min_size=1,
            max_size=10,
        )
    )
    def test_recover_quarantines_worker_held_and_preserves_others(self, specs):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / 'hub.db'
            store = Store(db_path)
            created = []
            try:
                for idx, (target_state, mode, has_ws) in enumerate(specs):
                    spec = {
                        'agent': 'fake',
                        'prompt': f'p-{idx}',
                        'cwd': str(root),
                        'mode': mode,
                    }
                    if has_ws:
                        spec['workspace'] = str(root / f'existing-ws-{idx}')
                    task = store.create(f'req-{idx}', spec)
                    tid = task['id']
                    if target_state in WORKER_HELD_STATES:
                        store.update(tid, state=target_state)
                    elif target_state in TERMINAL:
                        store.finish(tid, target_state, {'done': True})
                    created.append((tid, target_state, mode, has_ws))
            finally:
                store.close()

            # Simulate service restart with a fresh Store instance.
            restarted = Store(db_path)
            try:
                restarted.recover(planned_workspace=lambda t: str(root / f"planned-{t['id']}"))
                self.assertEqual(restarted.list(WORKER_HELD_STATES), [])

                quarantined_ids = {t['id'] for t in restarted.list_quarantined()}
                for tid, orig_state, mode, has_ws in created:
                    row = restarted.get(tid)
                    if orig_state in WORKER_HELD_STATES:
                        self.assertEqual(row['state'], 'interrupted')
                        self.assertTrue(row.get('workspace_quarantined'))
                        self.assertIn(tid, quarantined_ids)
                        if mode == 'edit_worktree' and not has_ws:
                            self.assertEqual(row.get('workspace'), str(root / f'planned-{tid}'))
                    else:
                        self.assertEqual(row['state'], orig_state)
                        self.assertFalse(row.get('workspace_quarantined', False))
                        self.assertNotIn(tid, quarantined_ids)

                # Second recover is a no-op.
                restarted.recover(planned_workspace=lambda t: str(root / 'should-not-overwrite'))
                self.assertEqual({t['id'] for t in restarted.list_quarantined()}, quarantined_ids)

                # Clearing quarantine succeeds on terminal tasks and rejects queued tasks.
                terminal_q = [tid for tid, s, _, _ in created if s in WORKER_HELD_STATES]
                if terminal_q:
                    cleared = restarted.clear_workspace_quarantine(terminal_q, 'verified')
                    self.assertEqual(set(cleared), set(terminal_q))
                    self.assertEqual(restarted.list_quarantined(), [])

                queued_ids = [tid for tid, s, _, _ in created if s == 'queued']
                if queued_ids:
                    with self.assertRaises(HubError) as ctx:
                        restarted.clear_workspace_quarantine(queued_ids[:1], 'invalid')
                    self.assertEqual(ctx.exception.code, 'WORKSPACE_BUSY')
            finally:
                restarted.close()


if __name__ == '__main__':
    unittest.main()
