import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

from agent_hub.client import Client
from agent_hub.daemon import DRAIN_POLL_SECONDS, make_server
from agent_hub.models import HubError
from agent_hub.service import Service
from hub_fixtures import with_work_item


class Gate:
    """Runs until released; honours cancel unless it is told to hang."""
    capabilities = ['read_only']
    remote_cancel = True

    def __init__(self, hang=False):
        self.release = threading.Event()
        self.hang = hang

    def diagnose(self):
        return {'available': True}

    def run(self, task, cancel, event):
        while not self.release.wait(.02):
            if cancel.is_set() and not self.hang:
                raise HubError('CANCELLED', '任务已取消')
        return {'answer': task['prompt']}


def wait_for(check, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(.02)
    return check()


class DrainTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.gate = Gate()
        self.addCleanup(self.gate.release.set)
        self.service = Service(self.root / 'data', {'gate': self.gate})
        self.closed = False
        self.addCleanup(self._close)
        self.server = make_server(self.service, 'secret')
        self.serving = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.serving.start()

    def _close(self):
        if not self.closed:
            self.closed = True
            self.server.shutdown(); self.serving.join(10)
            self.server.server_close()
            self.service.close()

    def post(self, path, body):
        request = urllib.request.Request('http://127.0.0.1:%d%s' % (self.server.server_port, path),
                                         data=json.dumps(body).encode(), headers={
                                             'Authorization': 'Bearer secret', 'Content-Type': 'application/json'})
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.load(response)

    def health(self):
        request = urllib.request.Request('http://127.0.0.1:%d/health' % self.server.server_port,
                                         headers={'Authorization': 'Bearer secret'})
        with urllib.request.urlopen(request, timeout=10) as response:
            return json.load(response)

    def submit(self, request_id, cwd):
        cwd.mkdir(exist_ok=True)
        return self.service.call('submit_task', with_work_item(self.service, dict(
            request_id=request_id, agent='gate', prompt=request_id, cwd=str(cwd), mode='read_only')))

    def state(self, task):
        return self.service.store.get(task['id'])['state']

    def test_drain_finishes_running_work_keeps_queued_and_exits(self):
        running = self.submit('running', self.root / 'a')
        self.assertTrue(wait_for(lambda: self.state(running) == 'running'))
        reply = self.post('/shutdown', {'drain': True, 'timeout_seconds': 60})
        self.assertEqual((reply['draining'], reply['running']), (True, 1))
        self.assertTrue(self.post('/shutdown', {'drain': True})['already'])
        queued = self.submit('queued', self.root / 'b')
        time.sleep(1.5)  # more than one scheduler pass
        self.assertEqual(self.state(queued), 'queued')
        self.assertTrue(self.health()['draining'])
        self.gate.release.set()
        self.serving.join(15)
        self.assertFalse(self.serving.is_alive(), 'drain did not shut the server down')
        self.assertEqual(self.state(running), 'succeeded')
        self.assertEqual(self.state(queued), 'queued')
        self._close()
        # The queued task survives the restart and runs under the next daemon.
        restarted = Service(self.root / 'data', {'gate': self.gate})
        try:
            self.assertTrue(wait_for(lambda: restarted.store.get(queued['id'])['state'] == 'succeeded', 15))
        finally:
            restarted.close()

    def test_drain_timeout_resumes_dispatch_without_stopping(self):
        running = self.submit('long', self.root / 'a')
        self.assertTrue(wait_for(lambda: self.state(running) == 'running'))
        with self.assertLogs('agent_hub.daemon', level='WARNING') as logs:
            self.post('/shutdown', {'drain': True, 'timeout_seconds': .3})
            queued = self.submit('later', self.root / 'b')
            self.assertTrue(wait_for(lambda: not self.health()['draining']))
        self.assertIn('排空超时', logs.output[-1])
        self.assertTrue(self.serving.is_alive())
        self.assertTrue(wait_for(lambda: self.state(queued) == 'running', 15))
        self.assertEqual(self.state(running), 'running')

    def test_stop_during_drain_is_not_reported_as_drain_timeout(self):
        running = self.submit('running', self.root / 'a')
        self.assertTrue(wait_for(lambda: self.state(running) == 'running'))
        self.post('/shutdown', {'drain': True, 'timeout_seconds': 60})
        # A plain stop overtaking the drain: run() logs that stop, the drain must stay quiet.
        with self.assertNoLogs('agent_hub.daemon', level='WARNING'):
            self.service.stopping.set()
            time.sleep(4 * DRAIN_POLL_SECONDS)
        self.assertTrue(self.health()['draining'])

    def test_health_does_not_wait_for_the_scheduler_lock(self):
        running = self.submit('running', self.root / 'a')
        self.assertTrue(wait_for(lambda: self.state(running) == 'running'))
        held, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def hold():
            with self.service.lock:
                held.set()
                release.wait(5)
        threading.Thread(target=hold, daemon=True).start()
        self.assertTrue(held.wait(5))
        started = time.monotonic()
        health = self.health()
        elapsed = time.monotonic() - started
        release.set()
        self.assertLess(elapsed, 2, 'health queued behind Service.lock')
        self.assertEqual(health['running'], 1)

    def test_bad_drain_request_is_rejected(self):
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.post('/shutdown', {'drain': 'yes'})
        self.assertEqual(error.exception.code, 400)
        self.assertTrue(self.serving.is_alive())

    def test_forced_stop_is_not_reported_as_a_user_cancel(self):
        stopped = self.submit('stopped', self.root / 'a')
        user = self.submit('user', self.root / 'b')
        self.assertTrue(wait_for(lambda: self.state(stopped) == self.state(user) == 'running'))
        self.service.call('cancel_task', {'task_id': user['id']})
        self.assertTrue(wait_for(lambda: self.state(user) == 'cancelled'))
        self._close()
        store = self.service.store
        self.assertEqual(store.get(stopped['id'])['result']['error_code'], 'SERVICE_STOPPED')
        self.assertEqual(store.get(user['id'])['result']['error_code'], 'CANCELLED')


class CloseBudgetTests(unittest.TestCase):
    def test_hung_runners_share_one_join_budget(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gate = Gate(hang=True)
            service = Service(root / 'data', {'gate': gate})
            service.worker_join_seconds = .5
            try:
                tasks = []
                for i in range(3):
                    (root / str(i)).mkdir()
                    tasks.append(service.call('submit_task', with_work_item(service, dict(
                        request_id='hung-%d' % i, agent='gate', prompt='x', cwd=str(root / str(i)), mode='read_only'))))
                self.assertTrue(wait_for(lambda: len(service.active) == 3))
                started = time.monotonic()
                service.close()
                # 0.5 s in total for the three runners, not 0.5 s each in turn (or 20 s each before).
                self.assertLess(time.monotonic() - started, 1.4)
            finally:
                gate.release.set()
                time.sleep(.2)


@unittest.skipIf(os.name == 'nt', 'POSIX daemon process')
class ClientRestartTests(unittest.TestCase):
    def test_drain_stop_waits_for_exit_and_restart_starts_new_code(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / 'config.json').write_text(json.dumps({'agents': {}}), encoding='utf-8')
            src = str(Path(__file__).resolve().parents[1] / 'src')
            env = dict(os.environ, AGENT_HUB_DATA_DIR=td,
                       PYTHONPATH=os.pathsep.join(filter(None, [src, os.environ.get('PYTHONPATH')])))
            run = lambda command: subprocess.run([sys.executable, '-m', 'agent_hub', command, '--timeout', '30'],
                                                 env=env, capture_output=True, text=True, timeout=120)
            first = run('restart')
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            started = json.loads(first.stdout)
            self.assertFalse(started['stopped'])
            self.assertEqual(len(started['build']['src_digest']), 16)
            second = json.loads(run('restart').stdout)
            self.assertTrue(second['stopped'])
            self.assertNotEqual(second['pid'], started['pid'])
            client = Client(root)
            try:
                os.kill(started['pid'], 0)
                self.fail('old daemon still running after a drained restart')
            except ProcessLookupError:
                pass
            stopped = subprocess.run([sys.executable, '-m', 'agent_hub', 'stop', '--drain', '--timeout', '30'],
                                     env=env, capture_output=True, text=True, timeout=120)
            self.assertEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)
            self.assertTrue(json.loads(stopped.stdout)['stopped'])
            self.assertIsNone(client._connection_pid())
            log = (root / 'daemon.log').read_text(encoding='utf-8')
            stamp = r'^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} INFO agent_hub\.daemon: '
            self.assertEqual(len(re.findall(stamp + '已启动 pid=%d commit=' % second['pid'], log, re.M)), 1, log)
            self.assertEqual(len(re.findall(stamp + '开始停止：排空完成', log, re.M)), 2, log)
            self.assertEqual(len(re.findall(stamp + '已停止 pid=', log, re.M)), 2, log)


if __name__ == '__main__':
    unittest.main()
