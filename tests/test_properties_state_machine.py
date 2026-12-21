"""Property-based tests for task state machine invariants."""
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
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
)

from agent_hub.models import TERMINAL
from agent_hub.store import WORKER_HELD_STATES, Store

try:
    from test_architecture_docs import ALLOWED_STATE_TRANSITIONS
except ImportError:
    from tests.test_architecture_docs import ALLOWED_STATE_TRANSITIONS


class _RecordingStore(Store):
    """Store subclass that records every attempted state transition for verification."""

    def __init__(self, path):
        super().__init__(path)
        self.transitions = []

    def create(self, request_id, spec, initial=None, *, before_insert=None, after_insert=None):
        existed = self.by_request(request_id) is not None
        task = super().create(request_id, spec, initial=initial,
                              before_insert=before_insert, after_insert=after_insert)
        if not existed:
            self.transitions.append(('[*]', task['state']))
        return task

    def _update_task(self, task_id, fields, *, emit_event):
        before = self.get(task_id)['state']
        target = fields.get('state', before)
        changed = super()._update_task(task_id, fields, emit_event=emit_event)
        if changed and target != before:
            self.transitions.append((before, target))
        return changed

    def apply_reconcile(self, request_id, task_id, observation, *, allow_complete=False,
                        result_path=None, expected_session=None, expected_baseline=None):
        before = self.get(task_id)['state']
        res = super().apply_reconcile(
            request_id, task_id, observation, allow_complete=allow_complete,
            result_path=result_path, expected_session=expected_session,
            expected_baseline=expected_baseline)
        after = self.get(task_id)['state']
        if after != before:
            self.transitions.append((before, after))
        return res


class TaskStateMachineModel(RuleBasedStateMachine):
    """Drives Store through valid and invalid state operations and checks invariants."""

    def __init__(self):
        super().__init__()
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = _RecordingStore(self.root / 'hub.db')
        self.tasks = {}  # task_id -> last known state
        self.terminal_snapshots = {}  # task_id -> state once terminal (excluding reconcile)
        self.seq = 0

    def teardown(self):
        self.store.close()
        self._tmp.cleanup()

    def _next_id(self, prefix):
        self.seq += 1
        return f'{prefix}-{self.seq}'

    def _sync_states(self):
        for tid in list(self.tasks):
            self.tasks[tid] = self.store.get(tid)['state']

    @initialize()
    def seed_initial_task(self):
        self.create_task('read_only')

    @rule(mode=st.sampled_from(['read_only', 'edit_worktree']))
    def create_task(self, mode):
        rid = self._next_id('req')
        spec = {
            'agent': 'fake',
            'prompt': 'run',
            'cwd': str(self.root),
            'mode': mode,
            'session_id': 'sess-1',
            'baseline': 'base-1',
        }
        task = self.store.create(rid, spec)
        self.tasks[task['id']] = task['state']

    @precondition(lambda self: any(s == 'queued' for s in self.tasks.values()))
    @rule(outcome=st.sampled_from(['running', 'cancelled', 'failed', 'interrupted']))
    def from_queued(self, outcome):
        tid = next(tid for tid, s in self.tasks.items() if s == 'queued')
        if outcome == 'running':
            self.store.update(tid, state='running')
        else:
            self.store.finish(tid, outcome, {'reason': outcome})
        self._sync_states()

    @precondition(lambda self: any(s == 'running' for s in self.tasks.values()))
    @rule(outcome=st.sampled_from([
        'queued', 'waiting_for_user', 'cancelling',
        'succeeded', 'failed', 'timed_out', 'cancelled', 'delivery_unknown', 'interrupted',
    ]))
    def from_running(self, outcome):
        tid = next(tid for tid, s in self.tasks.items() if s == 'running')
        if outcome in {'queued', 'waiting_for_user', 'cancelling'}:
            self.store.update(tid, state=outcome)
        else:
            self.store.finish(tid, outcome, {'reason': outcome})
        self._sync_states()

    @precondition(lambda self: any(s == 'waiting_for_user' for s in self.tasks.values()))
    @rule(outcome=st.sampled_from([
        'running', 'cancelling', 'timed_out', 'cancelled', 'failed', 'interrupted',
    ]))
    def from_waiting_for_user(self, outcome):
        tid = next(tid for tid, s in self.tasks.items() if s == 'waiting_for_user')
        if outcome in {'running', 'cancelling'}:
            self.store.update(tid, state=outcome)
        else:
            self.store.finish(tid, outcome, {'reason': outcome})
        self._sync_states()

    @precondition(lambda self: any(s == 'cancelling' for s in self.tasks.values()))
    @rule(outcome=st.sampled_from([
        'cancelled', 'timed_out', 'failed', 'interrupted', 'delivery_unknown',
    ]))
    def from_cancelling(self, outcome):
        tid = next(tid for tid, s in self.tasks.items() if s == 'cancelling')
        self.store.finish(tid, outcome, {'reason': outcome})
        self._sync_states()

    @precondition(lambda self: any(s in TERMINAL for s in self.tasks.values()))
    @rule(next_state=st.sampled_from(['queued', 'running', 'waiting_for_user', 'failed', 'succeeded']))
    def ordinary_update_on_terminal_is_noop(self, next_state):
        tid = next(tid for tid, s in self.tasks.items() if s in TERMINAL)
        before = self.store.get(tid)['state']
        if next_state in TERMINAL:
            changed = self.store.finish(tid, next_state, {'overwrite': True})
        else:
            changed = self.store.update(tid, state=next_state)
        assert changed is False, f'Terminal state {before} was overwritten to {next_state}'
        assert self.store.get(tid)['state'] == before

    @rule()
    def recover_clears_worker_held_states(self):
        self.store.recover(planned_workspace=lambda t: str(self.root / f"wt-{t['id']}"))
        self._sync_states()
        assert self.store.list(WORKER_HELD_STATES) == []

    @precondition(lambda self: any(s in {'interrupted', 'delivery_unknown'} for s in self.tasks.values()))
    @rule(valid_evidence=st.booleans())
    def reconcile_terminal(self, valid_evidence):
        tid = next(tid for tid, s in self.tasks.items() if s in {'interrupted', 'delivery_unknown'})
        before = self.store.get(tid)['state']
        marker = f'[HUB-END:{tid}]'
        result_path = self.root / f'result-{tid}.txt'
        result_path.write_text('done', encoding='utf-8')
        obs = {
            'status': 'completed',
            'answer': f'finished\n{marker}' if valid_evidence else 'incomplete',
            'session_id': 'sess-1',
            'baseline': 'base-1',
            'completion_evidence': {
                'reply_seq': 1,
                'marker': marker if valid_evidence else 'wrong',
                'idle_polls': 4 if valid_evidence else 1,
            },
        }
        res = self.store.apply_reconcile(
            self._next_id('rec'), tid, obs,
            allow_complete=valid_evidence,
            result_path=str(result_path),
        )
        after = self.store.get(tid)['state']
        if valid_evidence:
            assert res['completed'] is True
            assert after == 'succeeded'
        else:
            assert res['completed'] is False
            assert after == before
        self._sync_states()

    @invariant()
    def all_transitions_allowed_by_architecture_doc(self):
        for edge in self.store.transitions:
            assert edge in ALLOWED_STATE_TRANSITIONS, f'Disallowed transition: {edge}'
        for state in self.tasks.values():
            if state in TERMINAL:
                assert (state, '[*]') in ALLOWED_STATE_TRANSITIONS


TestTaskStateMachine = TaskStateMachineModel.TestCase
TestTaskStateMachine.settings = settings(
    max_examples=40,
    stateful_step_count=15,
    deadline=None,
    derandomize=True,
    database=None,
)


class StateMachinePropertyTests(unittest.TestCase):
    @settings(max_examples=30, deadline=None, derandomize=True, database=None)
    @given(
        ops=st.lists(
            st.sampled_from(['to_running', 'to_waiting', 'to_cancelling', 'recover', 'finish_ok', 'finish_fail']),
            min_size=1,
            max_size=12,
        ),
        mode=st.sampled_from(['read_only', 'edit_worktree']),
    )
    def test_recover_leaves_no_worker_held_and_respects_terminal(self, ops, mode):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = _RecordingStore(root / 'hub.db')
            try:
                task = store.create('req-1', {
                    'agent': 'fake',
                    'prompt': 'hi',
                    'cwd': str(root),
                    'mode': mode,
                })
                tid = task['id']
                for op in ops:
                    cur = store.get(tid)['state']
                    if op == 'to_running' and cur == 'queued':
                        store.update(tid, state='running')
                    elif op == 'to_waiting' and cur == 'running':
                        store.update(tid, state='waiting_for_user')
                    elif op == 'to_cancelling' and cur in {'running', 'waiting_for_user'}:
                        store.update(tid, state='cancelling')
                    elif op == 'finish_ok' and cur == 'running':
                        store.finish(tid, 'succeeded', {'answer': 'ok'})
                    elif op == 'finish_fail' and cur in {'queued', 'running', 'waiting_for_user', 'cancelling'}:
                        store.finish(tid, 'failed', {'error': 'boom'})
                    elif op == 'recover':
                        store.recover(planned_workspace=lambda t: str(root / 'planned'))
                        self.assertEqual(store.list(WORKER_HELD_STATES), [])
                        if cur in WORKER_HELD_STATES:
                            after = store.get(tid)
                            self.assertEqual(after['state'], 'interrupted')
                            self.assertTrue(after.get('workspace_quarantined'))

                final_state = store.get(tid)['state']
                if final_state in TERMINAL:
                    self.assertFalse(store.update(tid, state='running'))
                    self.assertFalse(store.finish(tid, 'cancelled', {'error': 'late'}))
                    self.assertEqual(store.get(tid)['state'], final_state)

                for edge in store.transitions:
                    self.assertIn(edge, ALLOWED_STATE_TRANSITIONS)
            finally:
                store.close()


if __name__ == '__main__':
    unittest.main()
