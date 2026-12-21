import io
import json
import sys
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

from agent_hub.__main__ import main as cli_main
from agent_hub.client import wait_for_tasks


class FakeClient:
    """Replays wait_for_task snapshots per task and records the cursors it was asked for."""
    def __init__(self, scripts):
        self.scripts = {k: list(v) for k, v in scripts.items()}
        self.calls = []

    def call(self, tool, arguments):
        assert tool == 'wait_for_task'
        self.calls.append((arguments['task_id'], arguments['after_seq'], arguments['timeout_seconds']))
        script = self.scripts[arguments['task_id']]
        return script.pop(0) if len(script) > 1 else script[0]


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        self.now += 1
        return self.now


class WaitForTasksTests(unittest.TestCase):
    def test_single_task_waits_until_terminal_and_only_fetches_new_events(self):
        client = FakeClient({'a': [
            {'state': 'running', 'next_seq': 5, 'timed_out': True},
            {'state': 'running', 'next_seq': 9, 'timed_out': True},
            {'state': 'succeeded', 'next_seq': 12},
        ]})
        outcome, tasks = wait_for_tasks(client, ['a'], 600, clock=Clock())
        self.assertEqual(outcome, 'done')
        self.assertEqual(tasks, [{'task_id': 'a', 'state': 'succeeded', 'needs_user': False}])
        self.assertEqual([c[1] for c in client.calls], [0, 5, 9])
        self.assertTrue(all(0 <= c[2] <= 10 for c in client.calls))

    def test_any_task_needing_the_user_returns_immediately(self):
        client = FakeClient({
            'a': [{'state': 'running', 'next_seq': 1}],
            'b': [{'state': 'waiting_for_user', 'needs_user': True, 'next_seq': 3}],
        })
        outcome, tasks = wait_for_tasks(client, ['a', 'b'], 600, clock=Clock())
        self.assertEqual(outcome, 'needs_user')
        self.assertEqual(tasks[1], {'task_id': 'b', 'state': 'waiting_for_user', 'needs_user': True})
        self.assertTrue(all(c[2] <= 2 for c in client.calls))

    def test_finished_tasks_are_not_polled_again_and_deadline_returns_timeout(self):
        client = FakeClient({
            'a': [{'state': 'failed', 'next_seq': 2}],
            'b': [{'state': 'running', 'next_seq': 4}],
        })
        outcome, tasks = wait_for_tasks(client, ['a', 'b'], 6, clock=Clock())
        self.assertEqual(outcome, 'timeout')
        self.assertEqual([t['state'] for t in tasks], ['failed', 'running'])
        self.assertEqual(sum(1 for c in client.calls if c[0] == 'a'), 1)


    def test_many_tasks_cannot_stretch_the_deadline(self):
        client = FakeClient({str(i): [{'state': 'running', 'next_seq': 1}] for i in range(10)})
        clock = Clock()
        outcome, tasks = wait_for_tasks(client, [str(i) for i in range(10)], 5, clock=clock)
        self.assertEqual(outcome, 'timeout')
        self.assertEqual(len(tasks), 10)
        # Concurrent round submits at most one call per task before deadline expires.
        self.assertLessEqual(len(client.calls), 20)

    def test_multiple_tasks_wait_concurrently(self):
        class SlowClient:
            def call(self, tool, arguments):
                assert tool == 'wait_for_task'
                time.sleep(0.15)
                return {'state': 'succeeded', 'next_seq': 1}

        started = time.monotonic()
        outcome, tasks = wait_for_tasks(SlowClient(), ['a', 'b', 'c', 'd', 'e'], 2.0)
        elapsed = time.monotonic() - started
        self.assertEqual(outcome, 'done')
        self.assertEqual(len(tasks), 5)
        self.assertLess(elapsed, 0.5)

    def test_outcome_priority_needs_user_over_timeout_and_done(self):
        client = FakeClient({
            'a': [{'state': 'succeeded', 'next_seq': 1}],
            'b': [{'state': 'running', 'next_seq': 1}],
            'c': [{'state': 'waiting_for_user', 'needs_user': True, 'next_seq': 2}],
        })
        outcome, tasks = wait_for_tasks(client, ['a', 'b', 'c'], 10, clock=Clock())
        self.assertEqual(outcome, 'needs_user')
        self.assertEqual([t['task_id'] for t in tasks], ['a', 'b', 'c'])


class WaitCliTests(unittest.TestCase):
    def _run_cli(self, argv, scripts):
        fake = FakeClient(scripts)
        buf = io.StringIO()
        with mock.patch.object(sys, 'argv', ['agent_hub', *argv]), \
             mock.patch('agent_hub.client.Client', return_value=fake), \
             redirect_stdout(buf):
            with self.assertRaises(SystemExit) as ctx:
                cli_main()
        return ctx.exception.code, json.loads(buf.getvalue()), fake

    def test_cli_accepts_multiple_task_ids_and_returns_priority_exit_code(self):
        code, payload, _ = self._run_cli(
            ['wait', 't1', 't2', '--timeout', '10'],
            {
                't1': [{'state': 'succeeded', 'next_seq': 1}],
                't2': [{'state': 'waiting_for_user', 'needs_user': True, 'next_seq': 2}],
            },
        )
        self.assertEqual(code, 3)
        self.assertEqual(payload['outcome'], 'needs_user')
        self.assertEqual(payload['tasks'], [
            {'task_id': 't1', 'state': 'succeeded', 'needs_user': False},
            {'task_id': 't2', 'state': 'waiting_for_user', 'needs_user': True},
        ])

    def test_cli_single_task_and_comma_separated_remain_compatible(self):
        code1, payload1, _ = self._run_cli(
            ['wait', 't1', '--timeout', '10'],
            {'t1': [{'state': 'succeeded', 'next_seq': 1}]},
        )
        self.assertEqual(code1, 0)
        self.assertEqual(payload1, {
            'outcome': 'done',
            'tasks': [{'task_id': 't1', 'state': 'succeeded', 'needs_user': False}],
        })

        code2, payload2, _ = self._run_cli(
            ['wait', 't1,t2', '--timeout', '10'],
            {
                't1': [{'state': 'succeeded', 'next_seq': 1}],
                't2': [{'state': 'failed', 'next_seq': 1}],
            },
        )
        self.assertEqual(code2, 0)
        self.assertEqual(len(payload2['tasks']), 2)

    def test_help_documents_wait_exit_codes_and_priority(self):
        buf = io.StringIO()
        with mock.patch.object(sys, 'argv', ['agent_hub', '--help']), redirect_stdout(buf):
            with self.assertRaises(SystemExit) as ctx:
                cli_main()
        self.assertEqual(ctx.exception.code, 0)
        help_text = ''.join(buf.getvalue().split())
        self.assertIn('needs_user>timeout>done', help_text)
        self.assertIn('0=done', help_text)
        self.assertIn('3=needs_user', help_text)
        self.assertIn('2=timeout', help_text)

if __name__ == '__main__':
    unittest.main()
