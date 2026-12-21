import http.server
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from agent_hub.__main__ import main as cli_main
from agent_hub.client import wait_for_tasks
from agent_hub.models import HubError


class FakeClient:
    """Replays get_task and wait_for_task snapshots per task and records calls."""
    def __init__(self, scripts, initial=None, missing=()):
        self.scripts = {k: list(v) for k, v in scripts.items()}
        self.initial = dict(initial or {})
        self.missing = set(missing)
        self.calls = []
        self.get_task_calls = []

    def call(self, tool, arguments):
        task_id = arguments['task_id']
        if tool == 'get_task':
            self.get_task_calls.append(task_id)
            if task_id in self.missing or task_id not in self.scripts:
                raise HubError('TASK_NOT_FOUND', '任务不存在')
            if task_id in self.initial:
                return dict(self.initial[task_id])
            return {'id': task_id, 'state': 'running'}
        assert tool == 'wait_for_task', f'unexpected tool: {tool}'
        self.calls.append((task_id, arguments['after_seq'], arguments['timeout_seconds']))
        if task_id in self.missing or task_id not in self.scripts:
            raise HubError('TASK_NOT_FOUND', '任务不存在')
        script = self.scripts[task_id]
        return script.pop(0) if len(script) > 1 else script[0]


class Clock:
    def __init__(self, step=1.0):
        self.now = 0.0
        self.step = step

    def __call__(self):
        self.now += self.step
        return self.now


class _StubDaemon:
    """Minimal loopback HTTP server mimicking daemon /health and /rpc for subprocess tests."""
    def __init__(self, handler_fn):
        self._handler_fn = handler_fn
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == '/health':
                    body = json.dumps({'ok': True}).encode('utf-8')
                    self.send_response(200)
                    self.send_header('Content-Type', 'application/json')
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self):
                length = int(self.headers.get('Content-Length', '0'))
                payload = json.loads(self.rfile.read(length).decode('utf-8'))
                result = outer._handler_fn(payload['tool'], payload['arguments'])
                body = json.dumps(result).encode('utf-8')
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except BrokenPipeError:
                    pass

            def log_message(self, format, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self):
        host, port = self.server.server_address
        return f'http://{host}:{port}'

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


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
        self.assertEqual(client.get_task_calls, [])
        self.assertEqual([c[1] for c in client.calls], [0, 5, 9])
        self.assertTrue(all(0 <= c[2] <= 10 for c in client.calls))

    def test_any_task_needing_the_user_returns_immediately(self):
        client = FakeClient({
            'a': [{'state': 'running', 'next_seq': 1}],
            'b': [{'state': 'waiting_for_user', 'needs_user': True, 'next_seq': 3}],
        })
        outcome, tasks = wait_for_tasks(client, ['a', 'b'], 600, clock=Clock())
        self.assertEqual(outcome, 'needs_user')
        self.assertEqual(client.get_task_calls, ['a', 'b'])
        self.assertEqual(tasks[1], {'task_id': 'b', 'state': 'waiting_for_user', 'needs_user': True})
        self.assertTrue(all(c[2] <= 2 for c in client.calls))

    def test_finished_tasks_are_not_polled_again_and_deadline_returns_timeout(self):
        client = FakeClient({
            'a': [{'state': 'failed', 'next_seq': 2}],
            'b': [{'state': 'running', 'next_seq': 4}],
        })
        outcome, tasks = wait_for_tasks(client, ['a', 'b'], 8, clock=Clock())
        self.assertEqual(outcome, 'timeout')
        self.assertEqual([t['state'] for t in tasks], ['failed', 'running'])
        self.assertEqual(sum(1 for c in client.calls if c[0] == 'a'), 1)

    def test_many_tasks_cannot_stretch_the_deadline(self):
        client = FakeClient({str(i): [{'state': 'running', 'next_seq': 1}] for i in range(10)})
        clock = Clock(step=0.5)
        outcome, tasks = wait_for_tasks(client, [str(i) for i in range(10)], 6, clock=clock)
        self.assertEqual(outcome, 'timeout')
        self.assertEqual(len(tasks), 10)
        self.assertTrue(all(c[2] <= 2 for c in client.calls))

    def test_multiple_tasks_complete_normally_across_rounds(self):
        client = FakeClient({
            'a': [
                {'state': 'running', 'next_seq': 2},
                {'state': 'succeeded', 'next_seq': 5},
            ],
            'b': [
                {'state': 'failed', 'next_seq': 3},
            ],
            'c': [
                {'state': 'running', 'next_seq': 1},
                {'state': 'running', 'next_seq': 4},
                {'state': 'cancelled', 'next_seq': 6},
            ],
        })
        outcome, tasks = wait_for_tasks(client, ['a', 'b', 'c'], 60, clock=Clock(step=0.1))
        self.assertEqual(outcome, 'done')
        self.assertEqual(tasks, [
            {'task_id': 'a', 'state': 'succeeded', 'needs_user': False},
            {'task_id': 'b', 'state': 'failed', 'needs_user': False},
            {'task_id': 'c', 'state': 'cancelled', 'needs_user': False},
        ])
        self.assertEqual(sum(1 for c in client.calls if c[0] == 'b'), 1)
        self.assertEqual([c[1] for c in client.calls if c[0] == 'c'], [0, 1, 4])

    def test_outcome_priority_needs_user_over_timeout_and_done(self):
        client = FakeClient({
            'a': [{'state': 'succeeded', 'next_seq': 1}],
            'b': [{'state': 'running', 'next_seq': 1}],
            'c': [{'state': 'waiting_for_user', 'needs_user': True, 'next_seq': 2}],
        })
        outcome, tasks = wait_for_tasks(client, ['a', 'b', 'c'], 10, clock=Clock(step=0.5))
        self.assertEqual(outcome, 'needs_user')
        self.assertEqual([t['task_id'] for t in tasks], ['a', 'b', 'c'])

    def test_needs_user_near_deadline_is_not_dropped(self):
        now = [0.0]

        def clock():
            return now[0]

        class NearDeadlineClient:
            def __init__(self):
                self.wait_calls = []

            def call(self, tool, arguments):
                if tool == 'get_task':
                    return {'id': arguments['task_id'], 'state': 'running'}
                self.wait_calls.append((arguments['task_id'], arguments['timeout_seconds']))
                if arguments['task_id'] == 'a':
                    # Polling 'a' finishes right past the deadline (1.0s).
                    now[0] = 1.05
                    return {'state': 'running', 'next_seq': 1}
                # 'b' is already waiting_for_user and must still be collected within grace window.
                now[0] = 1.06
                return {'state': 'waiting_for_user', 'needs_user': True, 'next_seq': 2}

        client = NearDeadlineClient()
        outcome, tasks = wait_for_tasks(client, ['a', 'b'], 1.0, clock=clock)
        self.assertEqual(outcome, 'needs_user')
        self.assertEqual(tasks, [
            {'task_id': 'a', 'state': 'running', 'needs_user': False},
            {'task_id': 'b', 'state': 'waiting_for_user', 'needs_user': True},
        ])
        self.assertEqual(client.wait_calls[1], ('b', 0))

    def test_missing_task_id_raises_task_not_found_before_waiting(self):
        client = FakeClient(
            scripts={'a': [{'state': 'waiting_for_user', 'needs_user': True, 'next_seq': 2}]},
            initial={'a': {'id': 'a', 'state': 'waiting_for_user'}},
            missing={'missing'},
        )
        with self.assertRaises(HubError) as ctx:
            wait_for_tasks(client, ['a', 'missing'], 10, clock=Clock())
        self.assertEqual(ctx.exception.code, 'TASK_NOT_FOUND')
        self.assertEqual(client.get_task_calls, ['a', 'missing'])
        self.assertEqual(client.calls, [])

    def test_subprocess_exits_promptly_after_timeout_even_when_server_is_slow(self):
        def handle_rpc(tool, arguments):
            if tool == 'get_task':
                return {'result': {'id': arguments['task_id'], 'state': 'running'}}
            if tool == 'wait_for_task':
                # Simulate a server call slower than the wait deadline.
                time.sleep(2.0)
                return {'result': {'state': 'running', 'next_seq': 1, 'timed_out': True}}
            return {'error': {'code': 'UNKNOWN_TOOL', 'message': tool}}

        repo_src = str(Path(__file__).resolve().parents[1] / 'src')
        env = dict(os.environ, PYTHONPATH=repo_src)
        with _StubDaemon(handle_rpc) as daemon, tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'connection.json').write_text(
                json.dumps({'url': daemon.url, 'token': 'test-token', 'pid': os.getpid()}),
                encoding='utf-8',
            )
            script = (
                'import json, sys, time\n'
                'from agent_hub.client import Client, wait_for_tasks\n'
                'client = Client(sys.argv[1])\n'
                't0 = time.monotonic()\n'
                'outcome, tasks = wait_for_tasks(client, ["t1", "t2"], 0.2)\n'
                'elapsed = time.monotonic() - t0\n'
                'print(json.dumps({"outcome": outcome, "tasks": tasks, "elapsed": elapsed}))\n'
                'raise SystemExit({"done": 0, "needs_user": 3, "timeout": 2}[outcome])\n'
            )
            started = time.monotonic()
            proc = subprocess.run(
                [sys.executable, '-c', script, tmp],
                env=env,
                capture_output=True,
                text=True,
                timeout=5,
            )
            wall_elapsed = time.monotonic() - started

        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        payload = json.loads(proc.stdout)
        self.assertEqual(payload['outcome'], 'timeout')
        self.assertEqual([t['task_id'] for t in payload['tasks']], ['t1', 't2'])
        self.assertLess(payload['elapsed'], 0.2 + 0.5)
        self.assertLess(wall_elapsed, 0.2 + 0.5 + 0.3)


class WaitCliTests(unittest.TestCase):
    def _run_cli(self, argv, scripts, initial=None, missing=()):
        fake = FakeClient(scripts, initial=initial, missing=missing)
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

    def test_cli_timeout_exit_code_beats_done_for_mixed_tasks(self):
        with mock.patch('agent_hub.client.time.monotonic', Clock(step=6.0)):
            code, payload, _ = self._run_cli(
                ['wait', 't1', 't2', '--timeout', '10'],
                {
                    't1': [{'state': 'succeeded', 'next_seq': 1}],
                    't2': [{'state': 'running', 'next_seq': 1}],
                },
                initial={
                    't1': {'id': 't1', 'state': 'succeeded'},
                    't2': {'id': 't2', 'state': 'running'},
                },
            )
        self.assertEqual(code, 2)
        self.assertEqual(payload['outcome'], 'timeout')
        self.assertEqual([t['state'] for t in payload['tasks']], ['succeeded', 'running'])

    def test_cli_missing_task_id_returns_error_immediately(self):
        code, payload, fake = self._run_cli(
            ['wait', 't1', 'missing', '--timeout', '10'],
            {'t1': [{'state': 'waiting_for_user', 'needs_user': True, 'next_seq': 1}]},
            initial={'t1': {'id': 't1', 'state': 'waiting_for_user'}},
            missing={'missing'},
        )
        self.assertEqual(code, 1)
        self.assertEqual(payload['error']['code'], 'TASK_NOT_FOUND')
        self.assertEqual(fake.calls, [])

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
