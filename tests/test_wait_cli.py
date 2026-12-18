import unittest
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
        outcome, _ = wait_for_tasks(client, [str(i) for i in range(10)], 5, clock=clock)
        self.assertEqual(outcome, 'timeout')
        self.assertLess(len(client.calls), 5)

if __name__ == '__main__':
    unittest.main()
