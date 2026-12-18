import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from agent_hub.config import scheduler_options
from agent_hub.models import HubError
from agent_hub.service import Service
from hub_fixtures import with_work_item


class Held:
    """Read-only executor whose runs stay open until released."""
    capabilities = ['read_only', 'delegate']
    remote_cancel = True

    def __init__(self, enforced, readonly_copy=False):
        self.enforced = enforced
        self.readonly_workspace_copy = readonly_copy
        self.release = {}
        self.lock = threading.Lock()

    def gate(self, prompt):
        with self.lock:
            return self.release.setdefault(prompt, threading.Event())

    def diagnose(self):
        return {'available': True}

    def permission_policy(self, mode):
        return {'enforced_by': 'test', 'enforced': self.enforced, 'allows_write': not self.enforced}

    def run(self, task, cancel, event):
        gate = self.gate(task['prompt'])
        while not gate.wait(.02):
            if cancel.is_set():
                raise HubError('CANCELLED', '任务已取消')
        return {'answer': task['prompt']}


def wait_for(check, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return True
        time.sleep(.02)
    return check()


class SharedReadOnlyTests(unittest.TestCase):
    def make(self, shared='safe'):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cwd = self.root / 'repo'
        self.cwd.mkdir()
        self.adapters = {'enforced': Held(True), 'copy': Held(False, readonly_copy=True), 'prompt': Held(False)}
        self.service = Service(self.root / 'data', self.adapters, shared_read_only=shared)
        self.addCleanup(self.service.close)
        self.addCleanup(self.release_all)

    def release_all(self):
        for adapter in self.adapters.values():
            with adapter.lock:
                for gate in adapter.release.values():
                    gate.set()
            adapter.gate('*')

    def submit(self, name, agent, mode='read_only'):
        return self.service.call('submit_task', with_work_item(self.service, dict(
            request_id=name, agent=agent, prompt=name, cwd=str(self.cwd), mode=mode)))

    def state(self, task):
        return self.service.store.get(task['id'])['state']

    def finish(self, task, agent):
        self.adapters[agent].gate(task['request_id']).set()  # prompt == request_id; public tasks omit prompt
        self.assertTrue(wait_for(lambda: self.state(task) == 'succeeded'), self.state(task))

    def test_readers_that_cannot_write_share_the_directory(self):
        self.make()
        first = self.submit('enforced-1', 'enforced')
        second = self.submit('enforced-2', 'enforced')
        third = self.submit('copy-1', 'copy')
        self.assertTrue(wait_for(lambda: {self.state(t) for t in (first, second, third)} == {'running'}))

    def test_prompt_only_read_only_still_holds_the_directory(self):
        self.make()
        reader = self.submit('reader', 'enforced')
        self.assertTrue(wait_for(lambda: self.state(reader) == 'running'))
        writer = self.submit('writer', 'prompt')
        time.sleep(1.2)
        self.assertEqual(self.state(writer), 'queued')
        self.finish(reader, 'enforced')
        self.assertTrue(wait_for(lambda: self.state(writer) == 'running'))
        later = self.submit('later', 'enforced')
        time.sleep(1.2)
        self.assertEqual(self.state(later), 'queued')
        self.finish(writer, 'prompt')
        self.assertTrue(wait_for(lambda: self.state(later) == 'running'))

    def test_a_waiting_writer_keeps_new_readers_out(self):
        self.make()
        reader = self.submit('reader', 'enforced')
        self.assertTrue(wait_for(lambda: self.state(reader) == 'running'))
        writer = self.submit('writer', 'prompt')
        late_reader = self.submit('late-reader', 'copy')
        time.sleep(1.2)
        self.assertEqual((self.state(writer), self.state(late_reader)), ('queued', 'queued'))
        self.finish(reader, 'enforced')
        self.assertTrue(wait_for(lambda: self.state(writer) == 'running'))
        self.assertEqual(self.state(late_reader), 'queued')
        self.finish(writer, 'prompt')
        self.assertTrue(wait_for(lambda: self.state(late_reader) == 'running'))

    def test_delegate_is_never_a_reader(self):
        self.make('all')
        reader = self.submit('reader', 'prompt')
        self.assertTrue(wait_for(lambda: self.state(reader) == 'running'))
        delegate = self.submit('delegate', 'prompt', mode='delegate')
        time.sleep(1.2)
        self.assertEqual(self.state(delegate), 'queued')

    def test_all_admits_prompt_only_readers_and_off_admits_none(self):
        self.make('all')
        first, second = self.submit('p1', 'prompt'), self.submit('p2', 'prompt')
        self.assertTrue(wait_for(lambda: self.state(first) == self.state(second) == 'running'))
        self.service.close()
        self.release_all()
        self.make('off')
        first, second = self.submit('e1', 'enforced'), self.submit('e2', 'enforced')
        self.assertTrue(wait_for(lambda: 'running' in {self.state(first), self.state(second)}))
        time.sleep(1.2)
        self.assertEqual(sorted([self.state(first), self.state(second)]), ['queued', 'running'])


class SharedReadOnlyConfigTests(unittest.TestCase):
    def test_option_defaults_to_safe_and_is_validated(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.assertEqual(scheduler_options(root)['shared_read_only'], 'safe')
            (root / 'config.json').write_text(json.dumps({'concurrency': {'shared_read_only': 'all'}}))
            self.assertEqual(scheduler_options(root)['shared_read_only'], 'all')
            (root / 'config.json').write_text(json.dumps({'concurrency': {'shared_read_only': True}}))
            with self.assertRaises(HubError):
                scheduler_options(root)


if __name__ == '__main__':
    unittest.main()
